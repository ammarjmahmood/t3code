#!/usr/bin/env python3
"""Mirror T3 Code conversations natively into Antigravity Desktop and Cursor/Grok Build.

Safe, idempotent, WAL-aware mirroring:
  1. Antigravity: copies conversations/<id>.db via SQLite Online Backup API,
     mirrors brain/<id>/ artifacts, and upserts rows into ~/.gemini/antigravity/conversation_summaries.db
     with app_data_dir='antigravity' (only when T3's copy is newer than native).
  2. Cursor / Grok Build: mirrors ~/.cursor/projects/<slug>/agent-transcripts/<id>/<id>.jsonl
     into ~/.grok/agent-host-daemon/projects/<slug>/agent-transcripts/<id>/<id>.jsonl
     and maintains ~/.grok/agent-host-daemon/sessions/<id>/meta.json for T3-originated sessions.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

HOME = Path.home()
T3_HOME = Path(os.environ.get("T3CODE_HOME", HOME / ".t3"))
T3_DB = T3_HOME / "userdata" / "statev2.sqlite"
NATIVE_AGY_DIR = HOME / ".gemini" / "antigravity"
CURSOR_PROJECTS_DIR = HOME / ".cursor" / "projects"
GROK_DAEMON_DIR = HOME / ".grok" / "agent-host-daemon"


def sqlite_safe_copy(src: Path, dst: Path) -> None:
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


def mirror_antigravity() -> dict:
    """Mirror all T3 Antigravity ACP conversations into native ~/.gemini/antigravity."""
    stats = {"profiles": 0, "conversations_mirrored": 0, "skipped_older": 0, "errors": []}
    if not NATIVE_AGY_DIR.is_dir():
        return stats

    native_sum_db = NATIVE_AGY_DIR / "conversation_summaries.db"
    if not native_sum_db.exists():
        return stats

    profiles = sorted(glob.glob(str(T3_HOME / "userdata" / "providers" / "antigravity" / "*" / "antigravity-acp")))
    stats["profiles"] = len(profiles)

    dst_conn = sqlite3.connect(str(native_sum_db), timeout=5.0)
    dst_conn.execute("PRAGMA busy_timeout = 5000")
    try:
        dst_cols = [r[1] for r in dst_conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
        if not dst_cols:
            return stats

        existing_mtime = {
            r[0]: (r[1] or "")
            for r in dst_conn.execute("SELECT conversation_id, last_modified_time FROM conversation_summaries").fetchall()
        }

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
                dst_lmt = existing_mtime.get(cid, "")
                src_db_file = prof / "conversations" / f"{cid}.db"
                dst_db_file = NATIVE_AGY_DIR / "conversations" / f"{cid}.db"

                # Only mirror if native doesn't have it or T3's copy is strictly newer
                if dst_lmt and dst_lmt >= src_lmt and (dst_db_file.exists() or not src_db_file.exists()):
                    stats["skipped_older"] += 1
                    continue

                try:
                    if src_db_file.exists():
                        sqlite_safe_copy(src_db_file, dst_db_file)
                    mirror_brain_dir(prof / "brain" / cid, NATIVE_AGY_DIR / "brain" / cid)

                    # Copy matching annotations if any
                    src_ann_dir = prof / "annotations"
                    if src_ann_dir.is_dir():
                        dst_ann_dir = NATIVE_AGY_DIR / "annotations"
                        dst_ann_dir.mkdir(parents=True, exist_ok=True)
                        for ann in src_ann_dir.glob(f"*{cid}*"):
                            if ann.is_file():
                                shutil.copy2(ann, dst_ann_dir / ann.name)

                    values = []
                    for c in common_cols:
                        if c == "app_data_dir":
                            values.append("antigravity")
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
                    existing_mtime[cid] = src_lmt
                    stats["conversations_mirrored"] += 1
                except Exception as exc:
                    stats["errors"].append(f"mirror {cid}: {exc}")
    finally:
        dst_conn.close()
    return stats


def load_t3_cursor_titles() -> dict[str, tuple[str, str]]:
    """Map Cursor native session/agent IDs to (title, workspace_root) from T3's statev2.sqlite."""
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
                if nid and ref.get("driver") == "cursor":
                    mapping[str(nid)] = (str(title or ""), str(ws_root or ""))
            except Exception:
                pass
    except Exception:
        pass
    return mapping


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
            ag = res["antigravity"]["conversations_mirrored"]
            cg = res["cursor_grok"]["transcripts_mirrored"]
            if ag or cg:
                print(json.dumps(res), flush=True)
            time.sleep(interval)
    else:
        print(json.dumps(run_once(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
