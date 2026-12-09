#!/usr/bin/env python3
"""Mirror T3 Code conversations natively into Antigravity Desktop and Cursor/Grok Build.

Safe, idempotent, WAL-aware mirroring:
  1. Antigravity: copies conversations/<id>.db via SQLite Online Backup API,
     patches trajectory metadata so mirrored ACP chats appear in Antigravity Desktop
     (project_id='outside-of-project' when unset, trajectory_meta.source=1, clean titles),
     mirrors brain/<id>/ artifacts, and upserts rows into ~/.gemini/antigravity/conversation_summaries.db
     and agyhub_summaries_proto.pb (only overwriting conversations/<id>.db when T3's copy is newer).
  2. Cursor / Grok Build: mirrors ~/.cursor/projects/<slug>/agent-transcripts/<id>/<id>.jsonl
     into ~/.grok/agent-host-daemon/projects/<slug>/agent-transcripts/<id>/<id>.jsonl
     and maintains ~/.grok/agent-host-daemon/sessions/<id>/meta.json for T3-originated sessions.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

HOME = Path.home()
T3_HOME = Path(os.environ.get("T3CODE_HOME", HOME / ".t3"))
T3_DB = T3_HOME / "userdata" / "statev2.sqlite"
NATIVE_AGY_DIR = HOME / ".gemini" / "antigravity"
DEFAULT_AGY_PROJECT_ID = "outside-of-project"
CURSOR_PROJECTS_DIR = HOME / ".cursor" / "projects"
GROK_DAEMON_DIR = HOME / ".grok" / "agent-host-daemon"


def _pb_encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_encode_bytes(field_num: int, data: bytes) -> bytes:
    return _pb_encode_varint((field_num << 3) | 2) + _pb_encode_varint(len(data)) + data


def _pb_parse_entries(buf: bytes) -> list[tuple[int, int, bytes, bytes]] | None:
    """Parse protobuf wire bytes into (field_num, wire_type, payload, full_raw_chunk)."""
    i = 0
    n = len(buf)
    entries: list[tuple[int, int, bytes, bytes]] = []
    while i < n:
        start = i
        key = 0
        shift = 0
        while True:
            if i >= n:
                return None
            b = buf[i]
            i += 1
            key |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return None
        fn = key >> 3
        wt = key & 7
        if fn == 0:
            return None
        val_start = i
        if wt == 0:
            while True:
                if i >= n:
                    return None
                b = buf[i]
                i += 1
                if not (b & 0x80):
                    break
            payload = buf[val_start:i]
        elif wt == 1:
            if i + 8 > n:
                return None
            i += 8
            payload = buf[val_start:i]
        elif wt == 2:
            ln = 0
            shift = 0
            while True:
                if i >= n:
                    return None
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return None
            if i + ln > n:
                return None
            payload = buf[i : i + ln]
            i += ln
        elif wt == 5:
            if i + 4 > n:
                return None
            i += 4
            payload = buf[val_start:i]
        else:
            return None
        entries.append((fn, wt, payload, buf[start:i]))
    return entries


def _pb_set_string(buf: bytes, field_num: int, value: str, *, only_if_empty: bool = False) -> bytes:
    entries = _pb_parse_entries(buf)
    if entries is None:
        return buf
    if only_if_empty:
        for fn, wt, payload, _ in entries:
            if fn == field_num and wt == 2 and payload:
                return buf
    encoded = _pb_encode_bytes(field_num, value.encode("utf-8"))
    out = bytearray()
    replaced = False
    for fn, wt, _, raw in entries:
        if fn == field_num and wt == 2:
            if not replaced:
                out.extend(encoded)
                replaced = True
        else:
            out.extend(raw)
    if not replaced:
        out.extend(encoded)
    return bytes(out)


def patch_trajectory_metadata_pb(buf: bytes, project_id: str) -> bytes:
    """Ensure TrajectoryMetadata protobuf has field 18 (project_id) populated."""
    if not buf or not project_id:
        return buf
    return _pb_set_string(buf, 18, project_id, only_if_empty=True)


def patch_raw_summary_pb(buf: bytes, project_id: str, title: str | None = None) -> bytes:
    """Patch TrajectorySummary protobuf so Antigravity Desktop indexes and displays it."""
    if not buf:
        return buf
    entries = _pb_parse_entries(buf)
    if entries is None:
        return buf
    out = bytearray()
    saw_title = False
    for fn, wt, payload, raw in entries:
        if title and fn == 1 and wt == 2:
            out.extend(_pb_encode_bytes(1, title.encode("utf-8")))
            saw_title = True
        elif title and fn == 15 and wt == 2:
            patched_ann = _pb_set_string(payload, 1, title)
            out.extend(_pb_encode_bytes(15, patched_ann))
        elif project_id and fn == 17 and wt == 2:
            patched_meta = patch_trajectory_metadata_pb(payload, project_id)
            out.extend(_pb_encode_bytes(17, patched_meta))
        else:
            out.extend(raw)
    if title and not saw_title:
        out.extend(_pb_encode_bytes(1, title.encode("utf-8")))
    return bytes(out)


def _is_generic_t3_wrapper_title(title: str) -> bool:
    t = (title or "").strip().lower()
    if not t or t.startswith("<"):
        return True
    return any(
        needle in t
        for needle in (
            "t3_code_instructions",
            "t3 code interaction",
            "t3 code instruction",
            "system instruction",
        )
    )


def _pbtxt_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")


def update_annotation_title(ann_file: Path, title: str) -> None:
    """Update title in annotations/<id>.pbtxt while preserving other fields like last_user_view_time."""
    if not title:
        return
    ann_file.parent.mkdir(parents=True, exist_ok=True)
    escaped = _pbtxt_escape(title)
    if ann_file.exists():
        content = ann_file.read_text(encoding="utf-8", errors="replace")
        if re.search(r'title:"(?:[^"\\]|\\.)*"', content):
            new_content = re.sub(r'title:"(?:[^"\\]|\\.)*"', lambda _: f'title:"{escaped}"', content, count=1)
        else:
            new_content = f'title:"{escaped}"' + (f" {content}" if content else "")
        if new_content != content:
            ann_file.write_text(new_content, encoding="utf-8")
    else:
        ann_file.write_text(f'title:"{escaped}"', encoding="utf-8")


def patch_antigravity_conversation_db(db_path: Path, project_id: str) -> bool:
    """Ensure a mirrored Antigravity conversation DB has native source=1 and project_id set."""
    if not db_path.exists():
        return False
    changed = False
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.execute("PRAGMA busy_timeout = 5000")
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "trajectory_meta" in tables:
            cur = conn.execute("UPDATE trajectory_meta SET source = 1 WHERE source = 17")
            if cur.rowcount > 0:
                changed = True
        if "trajectory_metadata_blob" in tables and project_id:
            row = conn.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'").fetchone()
            if row and isinstance(row[0], (bytes, bytearray)):
                patched = patch_trajectory_metadata_pb(bytes(row[0]), project_id)
                if patched != bytes(row[0]):
                    conn.execute("UPDATE trajectory_metadata_blob SET data = ? WHERE id = 'main'", (patched,))
                    changed = True
        if changed:
            conn.commit()
    finally:
        conn.close()
    return changed


def sync_agyhub_summaries_proto(proto_path: Path, updates: dict[str, bytes]) -> bool:
    """Update or insert (cid -> raw_summary) entries in agyhub_summaries_proto.pb atomically."""
    if not updates or not proto_path.exists():
        return False
    raw = proto_path.read_bytes()
    entries = _pb_parse_entries(raw)
    if entries is None:
        return False
    out = bytearray()
    seen: set[str] = set()
    changed = False
    for fn, wt, payload, chunk in entries:
        if fn == 1 and wt == 2:
            sub = _pb_parse_entries(payload)
            cid = None
            old_val = None
            if sub:
                for sfn, swt, spayload, _ in sub:
                    if sfn == 1 and swt == 2:
                        try:
                            cid = spayload.decode("utf-8")
                        except UnicodeDecodeError:
                            cid = None
                    elif sfn == 2 and swt == 2:
                        old_val = spayload
            if cid and cid in updates:
                seen.add(cid)
                new_val = updates[cid]
                if new_val != old_val:
                    new_entry = _pb_encode_bytes(1, cid.encode("utf-8")) + _pb_encode_bytes(2, new_val)
                    out.extend(_pb_encode_bytes(1, new_entry))
                    changed = True
                else:
                    out.extend(chunk)
                continue
        out.extend(chunk)
    for cid, new_val in updates.items():
        if cid not in seen:
            new_entry = _pb_encode_bytes(1, cid.encode("utf-8")) + _pb_encode_bytes(2, new_val)
            out.extend(_pb_encode_bytes(1, new_entry))
            changed = True
    if not changed:
        return False
    fd, tmp_name = tempfile.mkstemp(prefix=f".{proto_path.name}.", suffix=".tmp", dir=str(proto_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(bytes(out))
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, proto_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return True


def sqlite_safe_copy(src: Path, dst: Path, post_copy: Callable[[Path], None] | None = None) -> None:
    """Copy a live SQLite DB (including WAL pages) atomically using sqlite3.backup()."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    src_conn = None
    dst_conn = None
    try:
        src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5.0)
        dst_conn = sqlite3.connect(str(tmp_path), timeout=5.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None
        if post_copy is not None:
            post_copy(tmp_path)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, dst)
        # Clean stale WAL/SHM sidecars if native app is not holding them
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(dst) + suffix)
            if sidecar.exists() and sidecar.stat().st_size == 0:
                try:
                    sidecar.unlink()
                except OSError:
                    pass
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def mirror_brain_dir(src_brain: Path, dst_brain: Path) -> int:
    """Copy artifacts/metadata from T3 brain/<id> to native brain/<id> without copying giant raw logs."""
    if not src_brain.is_dir():
        return 0
    copied = 0
    for root, dirs, files in os.walk(src_brain):
        rel_root = Path(root).relative_to(src_brain)
        # Skip massive raw transcript logs and temp caches
        dirs[:] = [d for d in dirs if d not in (".system_generated", "tempmediaStorage")]
        target_root = dst_brain / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for fname in files:
            sfile = Path(root) / fname
            dfile = target_root / fname
            if not sfile.is_file() or sfile.is_symlink():
                continue
            if not dfile.exists() or sfile.stat().st_mtime > dfile.stat().st_mtime + 0.5:
                shutil.copy2(sfile, dfile)
                copied += 1
    return copied


def load_t3_thread_titles(driver: str) -> dict[str, tuple[str, str]]:
    """Map native provider thread/conversation IDs to (title, workspace_root) from T3's statev2.sqlite."""
    mapping: dict[str, tuple[str, str]] = {}
    if not T3_DB.exists():
        return mapping
    try:
        conn = sqlite3.connect(f"file:{T3_DB}?mode=ro", uri=True, timeout=5.0)
        rows = conn.execute(
            """
            SELECT pt.payload_json, t.title, p.workspace_root
            FROM orchestration_v2_projection_provider_threads pt
            JOIN orchestration_v2_projection_threads t ON t.thread_id = pt.thread_id
            LEFT JOIN projection_projects p ON p.project_id = t.project_id
            WHERE t.deleted_at IS NULL
            """
        ).fetchall()
        conn.close()
        for pt_json, title, ws_root in rows:
            try:
                pt = json.loads(pt_json)
                ref = pt.get("nativeThreadRef") or {}
                nid = ref.get("nativeId")
                if nid and ref.get("driver") == driver:
                    mapping[str(nid)] = (str(title or "").strip(), str(ws_root or "").strip())
            except Exception:
                pass
    except Exception:
        pass
    return mapping


def load_t3_cursor_titles() -> dict[str, tuple[str, str]]:
    """Map Cursor native session/agent IDs to (title, workspace_root) from T3's statev2.sqlite."""
    return load_t3_thread_titles("cursor")


def mirror_antigravity() -> dict:
    """Mirror all T3 Antigravity ACP conversations into native ~/.gemini/antigravity."""
    stats = {
        "profiles": 0,
        "conversations_mirrored": 0,
        "conversations_repaired": 0,
        "skipped_older": 0,
        "errors": [],
    }
    if not NATIVE_AGY_DIR.is_dir():
        return stats

    native_sum_db = NATIVE_AGY_DIR / "conversation_summaries.db"
    if not native_sum_db.exists():
        return stats

    profiles = sorted(glob.glob(str(T3_HOME / "userdata" / "providers" / "antigravity" / "*" / "antigravity-acp")))
    stats["profiles"] = len(profiles)
    t3_agy_titles = load_t3_thread_titles("antigravity")
    proto_updates: dict[str, bytes] = {}

    dst_conn = sqlite3.connect(str(native_sum_db), timeout=5.0)
    dst_conn.execute("PRAGMA busy_timeout = 5000")
    try:
        dst_cols = [r[1] for r in dst_conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
        if not dst_cols:
            return stats

        has_project_id = "project_id" in dst_cols
        has_raw_summary = "raw_summary" in dst_cols
        has_title = "title" in dst_cols
        has_preview = "preview" in dst_cols

        existing_rows: dict[str, dict] = {}
        sel_cols = ["conversation_id", "last_modified_time"]
        if has_project_id:
            sel_cols.append("project_id")
        if has_title:
            sel_cols.append("title")
        if has_preview:
            sel_cols.append("preview")
        if has_raw_summary:
            sel_cols.append("raw_summary")
        for r in dst_conn.execute(f"SELECT {', '.join(sel_cols)} FROM conversation_summaries").fetchall():
            rec = dict(zip(sel_cols, r))
            existing_rows[rec["conversation_id"]] = rec

        for prof_str in profiles:
            prof = Path(prof_str)
            src_sum_db = prof / "conversation_summaries.db"
            if not src_sum_db.exists():
                continue
            try:
                src_conn = sqlite3.connect(f"file:{src_sum_db}?mode=ro", uri=True, timeout=5.0)
                src_conn.row_factory = sqlite3.Row
                src_cols = [r[1] for r in src_conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
                common_cols = [c for c in dst_cols if c in src_cols]
                col_list = ", ".join(f'"{c}"' for c in common_cols)
                rows = src_conn.execute(
                    f"SELECT {col_list} FROM conversation_summaries WHERE app_data_dir = 'antigravity-acp'"
                ).fetchall()
                src_conn.close()
            except Exception as exc:
                stats["errors"].append(f"read {src_sum_db}: {exc}")
                continue

            for row in rows:
                cid = row["conversation_id"]
                src_lmt = str(row["last_modified_time"] or "")
                dst_rec = existing_rows.get(cid)
                dst_lmt = str((dst_rec or {}).get("last_modified_time") or "")
                src_db_file = prof / "conversations" / f"{cid}.db"
                dst_db_file = NATIVE_AGY_DIR / "conversations" / f"{cid}.db"
                dst_ann_file = NATIVE_AGY_DIR / "annotations" / f"{cid}.pbtxt"

                t3_title, _ = t3_agy_titles.get(cid, ("", ""))

                # If native copy is already at least as new, do not clobber conversations/<id>.db;
                # only repair missing project_id / ACP source / generic wrapper title in place.
                if dst_rec and dst_lmt and dst_lmt >= src_lmt and (dst_db_file.exists() or not src_db_file.exists()):
                    cur_pid = str(dst_rec.get("project_id") or "")
                    cur_title = str(dst_rec.get("title") or "")
                    cur_preview = str(dst_rec.get("preview") or "")
                    cur_raw = dst_rec.get("raw_summary")
                    target_pid = cur_pid or DEFAULT_AGY_PROJECT_ID
                    override_title = (
                        t3_title if t3_title and _is_generic_t3_wrapper_title(cur_title) else None
                    )
                    new_raw = (
                        patch_raw_summary_pb(bytes(cur_raw), target_pid, title=override_title)
                        if isinstance(cur_raw, (bytes, bytearray))
                        else cur_raw
                    )
                    needs_summary_repair = (
                        (has_project_id and cur_pid != target_pid)
                        or (override_title is not None and has_title and cur_title != override_title)
                        or (has_raw_summary and new_raw != cur_raw)
                    )
                    try:
                        db_repaired = False
                        if needs_summary_repair or cur_pid == "":
                            db_repaired = patch_antigravity_conversation_db(dst_db_file, target_pid)
                        if needs_summary_repair:
                            set_parts = []
                            set_vals = []
                            if has_project_id:
                                set_parts.append('"project_id" = ?')
                                set_vals.append(target_pid)
                            if override_title is not None and has_title:
                                set_parts.append('"title" = ?')
                                set_vals.append(override_title)
                            if override_title is not None and has_preview and _is_generic_t3_wrapper_title(cur_preview):
                                set_parts.append('"preview" = ?')
                                set_vals.append(override_title)
                            if has_raw_summary and isinstance(new_raw, (bytes, bytearray)):
                                set_parts.append('"raw_summary" = ?')
                                set_vals.append(new_raw)
                                proto_updates[cid] = bytes(new_raw)
                            if set_parts:
                                set_vals.append(cid)
                                dst_conn.execute(
                                    f"UPDATE conversation_summaries SET {', '.join(set_parts)} WHERE conversation_id = ?",
                                    set_vals,
                                )
                                dst_conn.commit()
                            if override_title is not None:
                                update_annotation_title(dst_ann_file, override_title)
                            dst_rec["project_id"] = target_pid
                            if override_title is not None:
                                dst_rec["title"] = override_title
                            if has_raw_summary:
                                dst_rec["raw_summary"] = new_raw
                        if needs_summary_repair or db_repaired:
                            stats["conversations_repaired"] += 1
                        else:
                            stats["skipped_older"] += 1
                    except Exception as exc:
                        stats["errors"].append(f"repair {cid}: {exc}")
                    continue

                try:
                    existing_pid = str((dst_rec or {}).get("project_id") or "")
                    src_pid = str(row["project_id"] or "") if "project_id" in common_cols else ""
                    target_pid = src_pid or existing_pid or DEFAULT_AGY_PROJECT_ID

                    src_title = str(row["title"] or "") if "title" in common_cols else ""
                    src_preview = str(row["preview"] or "") if "preview" in common_cols else ""
                    override_title = (
                        t3_title if t3_title and _is_generic_t3_wrapper_title(src_title) else None
                    )
                    effective_title = override_title or src_title

                    if src_db_file.exists():
                        sqlite_safe_copy(
                            src_db_file,
                            dst_db_file,
                            post_copy=lambda p, pid=target_pid: patch_antigravity_conversation_db(p, pid),
                        )
                    mirror_brain_dir(prof / "brain" / cid, NATIVE_AGY_DIR / "brain" / cid)

                    # Copy matching annotations if not already present (preserving native last_user_view_time)
                    src_ann_dir = prof / "annotations"
                    if src_ann_dir.is_dir():
                        dst_ann_dir = NATIVE_AGY_DIR / "annotations"
                        dst_ann_dir.mkdir(parents=True, exist_ok=True)
                        for ann in src_ann_dir.glob(f"*{cid}*"):
                            if ann.is_file():
                                target_ann = dst_ann_dir / ann.name
                                if not target_ann.exists():
                                    shutil.copy2(ann, target_ann)
                    if override_title is not None:
                        update_annotation_title(dst_ann_file, override_title)
                    elif effective_title and not dst_ann_file.exists():
                        update_annotation_title(dst_ann_file, effective_title)

                    values = []
                    patched_raw: bytes | None = None
                    for c in common_cols:
                        if c == "app_data_dir":
                            values.append("antigravity")
                        elif c == "project_id":
                            values.append(target_pid)
                        elif c == "title" and override_title is not None:
                            values.append(override_title)
                        elif c == "preview" and override_title is not None and _is_generic_t3_wrapper_title(src_preview):
                            values.append(override_title)
                        elif c == "raw_summary" and isinstance(row[c], (bytes, bytearray)):
                            patched_raw = patch_raw_summary_pb(bytes(row[c]), target_pid, title=override_title)
                            values.append(patched_raw)
                        else:
                            values.append(row[c])

                    placeholders = ", ".join("?" for _ in common_cols)
                    update_clause = ", ".join(
                        f'"{c}" = excluded."{c}"' for c in common_cols if c != "conversation_id"
                    )
                    dst_conn.execute(
                        f"INSERT INTO conversation_summaries ({col_list}) VALUES ({placeholders}) "
                        f"ON CONFLICT(conversation_id) DO UPDATE SET {update_clause}",
                        values,
                    )
                    dst_conn.commit()
                    if patched_raw is not None:
                        proto_updates[cid] = patched_raw
                    existing_rows[cid] = {
                        "conversation_id": cid,
                        "last_modified_time": src_lmt,
                        "project_id": target_pid,
                        "title": effective_title,
                        "preview": override_title if (override_title and _is_generic_t3_wrapper_title(src_preview)) else src_preview,
                        "raw_summary": patched_raw,
                    }
                    stats["conversations_mirrored"] += 1
                except Exception as exc:
                    stats["errors"].append(f"mirror {cid}: {exc}")

        if proto_updates:
            try:
                sync_agyhub_summaries_proto(NATIVE_AGY_DIR / "agyhub_summaries_proto.pb", proto_updates)
            except Exception as exc:
                stats["errors"].append(f"sync agyhub_summaries_proto: {exc}")
    finally:
        dst_conn.close()
    return stats


def infer_title_from_jsonl(jsonl_path: Path) -> str:
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("role") == "user":
                    content = (obj.get("message") or {}).get("content") or []
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "text":
                            txt = str(blk.get("text") or "").strip()
                            for sub in txt.splitlines():
                                sub = sub.strip()
                                if sub and not sub.startswith("[") and not sub.startswith("<"):
                                    return sub[:80]
    except Exception:
        pass
    return "T3 Cursor Chat"


def mirror_cursor_grok() -> dict:
    """Mirror T3 Cursor/Grok SDK transcripts into ~/.grok/agent-host-daemon."""
    stats = {"transcripts_mirrored": 0, "sessions_indexed": 0, "skipped_up_to_date": 0, "errors": []}
    if not CURSOR_PROJECTS_DIR.is_dir() or not GROK_DAEMON_DIR.is_dir():
        return stats

    t3_titles = load_t3_cursor_titles()

    for jsonl in CURSOR_PROJECTS_DIR.glob("*/agent-transcripts/*/*.jsonl"):
        try:
            slug = jsonl.parents[2].name
            session_id = jsonl.parent.name
            if not jsonl.is_file():
                continue

            dst_dir = GROK_DAEMON_DIR / "projects" / slug / "agent-transcripts" / session_id
            dst_jsonl = dst_dir / jsonl.name
            src_stat = jsonl.stat()

            if dst_jsonl.exists():
                dst_stat = dst_jsonl.stat()
                if dst_stat.st_mtime >= src_stat.st_mtime - 0.5 and dst_stat.st_size == src_stat.st_size:
                    stats["skipped_up_to_date"] += 1
                    continue

            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(jsonl, dst_jsonl)
            stats["transcripts_mirrored"] += 1

            # Create/update lightweight meta.json for T3-originated sessions (never touch native sessions)
            sess_dir = GROK_DAEMON_DIR / "sessions" / session_id
            meta_file = sess_dir / "meta.json"
            existing_meta = None
            if meta_file.exists():
                try:
                    existing_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except Exception:
                    existing_meta = None

            if existing_meta is None or existing_meta.get("origin") == "t3-code-mirror":
                title, ws_root = t3_titles.get(session_id, ("", ""))
                if not title:
                    title = infer_title_from_jsonl(jsonl)
                ws_paths = [ws_root] if ws_root else []
                now_ms = int(src_stat.st_mtime * 1000)
                created_ms = existing_meta.get("createdAtMs", now_ms) if existing_meta else now_ms
                meta = {
                    "schemaVersion": 1,
                    "sessionId": session_id,
                    "origin": "t3-code-mirror",
                    "createdAtMs": created_ms,
                    "updatedAtMs": now_ms,
                    "title": title,
                    "isArchived": False,
                    "workspacePaths": ws_paths,
                }
                sess_dir.mkdir(parents=True, exist_ok=True)
                meta_file.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
                os.chmod(meta_file, 0o600)
                stats["sessions_indexed"] += 1
        except Exception as exc:
            stats["errors"].append(f"{jsonl}: {exc}")

    return stats


def run_once() -> dict:
    return {
        "ok": True,
        "timestamp": int(time.time()),
        "antigravity": mirror_antigravity(),
        "cursor_grok": mirror_cursor_grok(),
    }


def main() -> int:
    if "--watch" in sys.argv:
        interval = 15.0
        for arg in sys.argv[1:]:
            if arg.startswith("--interval="):
                interval = max(3.0, float(arg.split("=", 1)[1]))
        print(f"native-chat-mirror watching every {interval}s", flush=True)
        while True:
            res = run_once()
            ag = (
                res["antigravity"]["conversations_mirrored"]
                + res["antigravity"].get("conversations_repaired", 0)
            )
            cg = res["cursor_grok"]["transcripts_mirrored"]
            if ag or cg:
                print(json.dumps(res), flush=True)
            time.sleep(interval)
    else:
        print(json.dumps(run_once(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
