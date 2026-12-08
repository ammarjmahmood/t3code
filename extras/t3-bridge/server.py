#!/usr/bin/env python3
"""Universal T3 Code Bridge (Streamable HTTP MCP + REST API + Web Form).

Lets any cloud/mobile assistant (Meta Muse, Hark Pro, Shortcuts, Telegram, etc.)
access T3 Code: list projects, browse/search/read all chats & threads,
continue existing chats, and launch new tasks across all configured agents.
"""
import html
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
HOST = os.environ.get("T3_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("T3_BRIDGE_PORT", "3779"))
T3_BIN = os.environ.get("T3_BIN", shutil.which("t3") or str(HOME / ".local" / "bin" / "t3"))
T3_HOME = Path(os.environ.get("T3CODE_HOME", HOME / ".t3"))
DB_PATH = str(T3_HOME / "userdata" / "statev2.sqlite")
TOKEN_FILE = os.environ.get("T3_BRIDGE_TOKEN_FILE", str(HOME / ".local" / "share" / "t3-bridge" / "token.txt"))
MAX_BODY = 2 * 1024 * 1024
MCP_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")

AGENT_DEFAULTS = {
    "claude": ("claudeAgent", "claude-opus-5-5"),
    "claudeagent": ("claudeAgent", "claude-opus-5-5"),
    "codex": ("codex", "gpt-6-luna"),
    "antigravity": ("antigravity", "gemini-4-neon"),
    "cursor": ("cursor", "auto"),
    "grok": ("cursor", "auto"),
    "opencode": ("opencode", "default"),
    "freebuff": ("freebuff", "freebuff-default"),
}


def load_or_create_token() -> str:
    os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
    if os.path.exists(TOKEN_FILE):
        tok = open(TOKEN_FILE, "r", encoding="utf-8").read().strip()
        if tok:
            return tok
    tok = secrets.token_urlsafe(24)
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(tok + "\n")
    os.chmod(TOKEN_FILE, 0o600)
    return tok


TOKEN = load_or_create_token()


def open_db() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def list_projects() -> list[dict]:
    try:
        conn = open_db()
        rows = conn.execute(
            """
            SELECT project_id, title, workspace_root, updated_at
            FROM projection_projects
            WHERE deleted_at IS NULL
            ORDER BY updated_at DESC
            """
        ).fetchall()
        conn.close()
        return [
            {
                "id": r["project_id"],
                "title": r["title"],
                "path": r["workspace_root"],
                "updatedAt": r["updated_at"],
            }
            for r in rows
        ]
    except Exception:
        return [{"id": "default", "title": "Home", "path": str(HOME), "updatedAt": None}]


def list_threads(
    project: str = "",
    query: str = "",
    limit: int = 30,
    offset: int = 0,
    include_archived: bool = False,
) -> dict:
    limit = max(1, min(int(limit or 30), 200))
    offset = max(0, int(offset or 0))
    conn = open_db()
    try:
        where = ["t.deleted_at IS NULL"]
        params: list = []
        if not include_archived:
            where.append("t.archived_at IS NULL")
        if project and project.strip():
            p = project.strip()
            where.append("(t.project_id = ? OR LOWER(COALESCE(p.title, '')) LIKE ? OR COALESCE(p.workspace_root, '') = ?)")
            params.extend([p, f"%{p.lower()}%", p])
        if query and query.strip():
            q = f"%{query.strip().lower()}%"
            where.append("LOWER(COALESCE(t.title, '')) LIKE ?")
            params.append(q)

        where_sql = " AND ".join(where)
        total = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM orchestration_v2_projection_threads t
            LEFT JOIN projection_projects p ON p.project_id = t.project_id
            WHERE {where_sql}
            """,
            params,
        ).fetchone()[0]

        rows = conn.execute(
            f"""
            SELECT
                t.thread_id,
                t.project_id,
                p.title AS project_title,
                p.workspace_root AS project_path,
                t.title,
                t.provider_instance_id,
                t.default_provider,
                t.created_at,
                t.updated_at,
                t.archived_at,
                t.payload_json,
                (SELECT COUNT(*) FROM orchestration_v2_projection_messages m WHERE m.thread_id = t.thread_id) AS message_count
            FROM orchestration_v2_projection_threads t
            LEFT JOIN projection_projects p ON p.project_id = t.project_id
            WHERE {where_sql}
            ORDER BY t.updated_at DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()

        threads = []
        for r in rows:
            model = None
            try:
                payload = json.loads(r["payload_json"]) if r["payload_json"] else {}
                model = (payload.get("modelSelection") or {}).get("model")
            except Exception:
                pass
            threads.append(
                {
                    "threadId": r["thread_id"],
                    "projectId": r["project_id"],
                    "projectTitle": r["project_title"],
                    "projectPath": r["project_path"],
                    "title": r["title"],
                    "provider": r["provider_instance_id"] or r["default_provider"],
                    "model": model,
                    "messageCount": r["message_count"],
                    "archived": bool(r["archived_at"]),
                    "createdAt": r["created_at"],
                    "updatedAt": r["updated_at"],
                }
            )
        return {"ok": True, "total": total, "limit": limit, "offset": offset, "threads": threads}
    finally:
        conn.close()


def search_chats(query: str, project: str = "", limit: int = 25) -> dict:
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "Missing query"}
    limit = max(1, min(int(limit or 25), 100))
    needle = q.lower()
    like_pat = f"%{needle}%"

    conn = open_db()
    try:
        where = ["t.deleted_at IS NULL"]
        params: list = []
        if project and project.strip():
            p = project.strip()
            where.append("(t.project_id = ? OR LOWER(COALESCE(p.title, '')) LIKE ?)")
            params.extend([p, f"%{p.lower()}%"])
        where_sql = " AND ".join(where)

        rows = conn.execute(
            f"""
            SELECT
                m.message_id,
                m.thread_id,
                m.role,
                m.created_at,
                m.payload_json,
                t.title AS thread_title,
                t.project_id,
                p.title AS project_title,
                t.updated_at AS thread_updated_at
            FROM orchestration_v2_projection_messages m
            JOIN orchestration_v2_projection_threads t ON t.thread_id = m.thread_id
            LEFT JOIN projection_projects p ON p.project_id = t.project_id
            WHERE {where_sql}
              AND (
                LOWER(COALESCE(json_extract(m.payload_json, '$.text'), '')) LIKE ?
                OR LOWER(COALESCE(t.title, '')) LIKE ?
              )
            ORDER BY m.created_at DESC
            LIMIT ?
            """,
            params + [like_pat, like_pat, limit * 3],
        ).fetchall()

        results = []
        seen_threads: dict[str, int] = {}
        for r in rows:
            tid = r["thread_id"]
            if seen_threads.get(tid, 0) >= 3:
                continue
            text = ""
            try:
                text = (json.loads(r["payload_json"]).get("text") or "").strip()
            except Exception:
                pass
            idx = text.lower().find(needle)
            if idx >= 0:
                start = max(0, idx - 120)
                end = min(len(text), idx + len(needle) + 220)
                snippet = ("..." if start > 0 else "") + text[start:end] + ("..." if end < len(text) else "")
            else:
                snippet = text[:280] + ("..." if len(text) > 280 else "")

            seen_threads[tid] = seen_threads.get(tid, 0) + 1
            results.append(
                {
                    "threadId": tid,
                    "threadTitle": r["thread_title"],
                    "projectId": r["project_id"],
                    "projectTitle": r["project_title"],
                    "messageId": r["message_id"],
                    "role": r["role"],
                    "createdAt": r["created_at"],
                    "snippet": snippet,
                }
            )
            if len(results) >= limit:
                break

        return {"ok": True, "query": q, "count": len(results), "matches": results}
    finally:
        conn.close()


def read_thread(
    thread_id: str,
    limit: int = 30,
    offset: int = 0,
    from_end: bool = True,
    max_chars_per_message: int = 4000,
) -> dict:
    tid = (thread_id or "").strip()
    if not tid:
        return {"ok": False, "error": "Missing thread_id"}
    limit = max(1, min(int(limit or 30), 200))
    offset = max(0, int(offset or 0))
    max_chars = max(200, min(int(max_chars_per_message or 4000), 20000))

    conn = open_db()
    try:
        trow = conn.execute(
            """
            SELECT
                t.thread_id, t.project_id, p.title AS project_title, p.workspace_root AS project_path,
                t.title, t.provider_instance_id, t.default_provider, t.created_at, t.updated_at,
                t.archived_at, t.payload_json
            FROM orchestration_v2_projection_threads t
            LEFT JOIN projection_projects p ON p.project_id = t.project_id
            WHERE t.thread_id = ? AND t.deleted_at IS NULL
            """,
            (tid,),
        ).fetchone()
        if not trow:
            return {"ok": False, "error": f"Thread not found: {tid}"}

        total_msgs = conn.execute(
            "SELECT COUNT(*) FROM orchestration_v2_projection_messages WHERE thread_id = ?",
            (tid,),
        ).fetchone()[0]

        order_sql = "DESC" if from_end else "ASC"
        mrows = conn.execute(
            f"""
            SELECT message_id, role, created_at, updated_at, payload_json
            FROM orchestration_v2_projection_messages
            WHERE thread_id = ?
            ORDER BY created_at {order_sql}, message_id {order_sql}
            LIMIT ? OFFSET ?
            """,
            (tid, limit, offset),
        ).fetchall()

        if from_end:
            mrows = list(reversed(mrows))

        messages = []
        for m in mrows:
            text = ""
            try:
                text = json.loads(m["payload_json"]).get("text") or ""
            except Exception:
                pass
            truncated = len(text) > max_chars
            messages.append(
                {
                    "messageId": m["message_id"],
                    "role": m["role"],
                    "createdAt": m["created_at"],
                    "text": text[:max_chars] + ("\n...[truncated]" if truncated else ""),
                    "truncated": truncated,
                    "fullLength": len(text),
                }
            )

        model = None
        try:
            payload = json.loads(trow["payload_json"]) if trow["payload_json"] else {}
            model = (payload.get("modelSelection") or {}).get("model")
        except Exception:
            pass

        return {
            "ok": True,
            "thread": {
                "threadId": trow["thread_id"],
                "projectId": trow["project_id"],
                "projectTitle": trow["project_title"],
                "projectPath": trow["project_path"],
                "title": trow["title"],
                "provider": trow["provider_instance_id"] or trow["default_provider"],
                "model": model,
                "archived": bool(trow["archived_at"]),
                "createdAt": trow["created_at"],
                "updatedAt": trow["updated_at"],
                "totalMessages": total_msgs,
            },
            "returnedMessages": len(messages),
            "offset": offset,
            "fromEnd": from_end,
            "messages": messages,
        }
    finally:
        conn.close()


def send_t3_message(thread_id: str, message: str, wait: bool = False) -> dict:
    tid = (thread_id or "").strip()
    msg = (message or "").strip()
    if not tid or not msg:
        return {"ok": False, "error": "Missing thread_id or message"}
    cmd = [T3_BIN, "thread", "send", "--json"]
    if wait:
        cmd.append("--wait")
    cmd.extend([tid, msg])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600 if wait else 30)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    try:
        parsed = json.loads(out) if out else {}
    except Exception:
        parsed = {"raw": out}
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "threadId": tid,
        "result": parsed,
        "stderr": err or None,
    }


def run_t3_task(prompt: str, agent: str = "claude", project: str = "", wait: bool = False) -> dict:
    provider, model = AGENT_DEFAULTS.get((agent or "claude").lower().strip(), ("claudeAgent", "claude-opus-5-5"))
    projects = list_projects()
    target_project = project.strip() if project else (projects[0]["id"] if projects else str(HOME))

    cmd = [T3_BIN, "thread", "start", "--provider", provider, "--model", model, "--json"]
    if wait:
        cmd.append("--wait")
    cmd.extend([target_project, prompt])

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600 if wait else 30)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    try:
        parsed = json.loads(out) if out else {}
    except Exception:
        parsed = {"raw": out}
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "provider": provider,
        "model": model,
        "project": target_project,
        "result": parsed,
        "stderr": err or None,
    }


MCP_TOOLS = [
    {
        "name": "t3_list_projects",
        "description": "List all T3 Code projects (id, title, workspace path).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "t3_list_threads",
        "description": "List T3 Code chats/threads across all projects (or one project), newest first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project id, title substring, or workspace path."},
                "query": {"type": "string", "description": "Optional case-insensitive title filter."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "include_archived": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "t3_search_chats",
        "description": "Search across all T3 Code chat titles and message bodies for a keyword or phrase.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search text to look for across chats."},
                "project": {"type": "string", "description": "Optional project id or title substring."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 25},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "t3_read_thread",
        "description": "Read a specific T3 Code chat/thread's metadata and messages.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Thread ID from t3_list_threads or t3_search_chats."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "from_end": {"type": "boolean", "default": True},
                "max_chars_per_message": {"type": "integer", "minimum": 200, "maximum": 20000, "default": 4000},
            },
            "required": ["thread_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "t3_send_message",
        "description": "Send a follow-up message into an existing T3 Code chat/thread.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "thread_id": {"type": "string", "description": "Target thread ID."},
                "message": {"type": "string", "description": "Message to send to the thread."},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["thread_id", "message"],
            "additionalProperties": False,
        },
    },
    {
        "name": "t3_start_thread",
        "description": "Start a new T3 Code chat/thread using Claude, Antigravity, Codex, Cursor, OpenCode, or Freebuff.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Task or prompt for the T3 agent."},
                "agent": {
                    "type": "string",
                    "enum": ["claude", "antigravity", "codex", "cursor", "opencode", "freebuff"],
                    "default": "claude",
                },
                "project": {"type": "string", "description": "Optional project id or path from t3_list_projects."},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
]


def handle_mcp(method: str, params: dict) -> dict:
    if method == "initialize":
        asked = params.get("protocolVersion")
        return {
            "result": {
                "protocolVersion": asked if asked in MCP_PROTOCOLS else MCP_PROTOCOLS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "t3-bridge", "version": "2.0.0"},
            }
        }
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return {"error": {"code": -32602, "message": "arguments must be an object"}}
        try:
            if name == "t3_list_projects":
                res = {"ok": True, "projects": list_projects()}
            elif name == "t3_list_threads":
                res = list_threads(
                    project=args.get("project", ""),
                    query=args.get("query", ""),
                    limit=args.get("limit", 30),
                    offset=args.get("offset", 0),
                    include_archived=bool(args.get("include_archived", False)),
                )
            elif name == "t3_search_chats":
                res = search_chats(
                    query=args.get("query", ""),
                    project=args.get("project", ""),
                    limit=args.get("limit", 25),
                )
            elif name == "t3_read_thread":
                res = read_thread(
                    thread_id=args.get("thread_id", ""),
                    limit=args.get("limit", 30),
                    offset=args.get("offset", 0),
                    from_end=bool(args.get("from_end", True)),
                    max_chars_per_message=args.get("max_chars_per_message", 4000),
                )
            elif name == "t3_send_message":
                res = send_t3_message(
                    thread_id=args.get("thread_id", ""),
                    message=args.get("message", ""),
                    wait=bool(args.get("wait", False)),
                )
            elif name == "t3_start_thread":
                res = run_t3_task(
                    prompt=args.get("prompt", ""),
                    agent=args.get("agent", "claude"),
                    project=args.get("project", ""),
                    wait=bool(args.get("wait", False)),
                )
            else:
                return {"error": {"code": -32602, "message": f"Unknown tool: {name}"}}
            return {
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": not bool(res.get("ok", True)),
                }
            }
        except Exception as exc:
            return {
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}],
                    "isError": True,
                }
            }
    return {"error": {"code": -32601, "message": "Method not found"}}


def render_html(token: str, message_html: str = "") -> bytes:
    projects = list_projects()
    proj_opts = "\n".join(
        f'<option value="{html.escape(p["id"])}">{html.escape(p["title"])}</option>'
        for p in projects
    )
    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>T3 Bridge</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 680px; margin: 24px auto; padding: 0 16px; background: #0f1115; color: #e8eaed; }}
  h1 {{ font-size: 1.35rem; margin-bottom: 4px; }}
  p.sub {{ color: #9aa0a6; margin-top: 0; font-size: 0.9rem; }}
  label {{ display: block; margin-top: 14px; font-weight: 600; font-size: 0.9rem; }}
  select, textarea, button {{ width: 100%; box-sizing: border-box; margin-top: 6px; padding: 10px 12px; border-radius: 8px; border: 1px solid #2b303b; background: #171a21; color: #e8eaed; font-size: 1rem; }}
  textarea {{ min-height: 120px; resize: vertical; }}
  button {{ margin-top: 16px; background: #2563eb; border: none; font-weight: 600; cursor: pointer; }}
  .box {{ margin-top: 16px; padding: 12px; border-radius: 8px; background: #171a21; border: 1px solid #2b303b; white-space: pre-wrap; font-family: monospace; font-size: 0.85rem; }}
  .row {{ display: flex; gap: 12px; }}
  .row > div {{ flex: 1; }}
  label.chk {{ display: flex; align-items: center; gap: 8px; font-weight: 400; }}
  label.chk input {{ width: auto; margin: 0; }}
</style>
</head>
<body>
  <h1>T3 Code Bridge</h1>
  <p class="sub">Streamable HTTP MCP at <code>/mcp</code> + REST API + Web Form for Muse, Hark Pro, Shortcuts, and Webhooks.</p>
  <form method="POST" action="/run?token={urllib.parse.quote(token)}">
    <div class="row">
      <div>
        <label for="agent">Agent</label>
        <select id="agent" name="agent">
          <option value="claude">Claude (Opus 5.5)</option>
          <option value="antigravity">Antigravity (Gemini 4 Neon)</option>
          <option value="codex">Codex (GPT-6 Luna)</option>
          <option value="cursor">Cursor / Grok Build</option>
          <option value="opencode">OpenCode</option>
          <option value="freebuff">Freebuff</option>
        </select>
      </div>
      <div>
        <label for="project">Project</label>
        <select id="project" name="project">
          {proj_opts}
        </select>
      </div>
    </div>
    <label for="prompt">Task / Prompt</label>
    <textarea id="prompt" name="prompt" placeholder="Describe what you want T3 Code to do..." required></textarea>
    <label class="chk"><input type="checkbox" name="wait" value="1"/> Wait for reply before returning</label>
    <button type="submit">Send to T3 Code</button>
  </form>
  {message_html}
</body>
</html>"""
    return page.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    timeout = 60

    def _authed(self) -> tuple[bool, str]:
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        q_tok = qs.get("token", [""])[0]
        auth = self.headers.get("Authorization", "")
        b_tok = auth[7:].strip() if auth.startswith("Bearer ") else ""
        x_tok = self.headers.get("X-API-Key", "").strip()
        tok = b_tok or x_tok or q_tok
        return (bool(tok) and secrets.compare_digest(tok, TOKEN), tok)

    def _send_json(self, code: int, obj: dict, headers: tuple = ()):
        data = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> str:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length < 0 or length > MAX_BODY:
            raise ValueError("Payload too large")
        return self.rfile.read(length).decode("utf-8", errors="replace") if length else ""

    def do_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        ok, _ = self._authed()
        if not ok:
            return self._send_json(401, {"ok": False, "error": "Unauthorized"}, (("WWW-Authenticate", "Bearer"),))
        if parsed.path == "/mcp":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send_json(405, {"ok": False, "error": "Method not allowed"})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            return self._send_json(200, {"ok": True, "service": "t3-bridge", "version": "2.0.0", "mcp": "/mcp"})

        ok, tok = self._authed()
        if not ok:
            return self._send_json(
                401,
                {"ok": False, "error": "Unauthorized. Pass Authorization: Bearer ... or ?token=..."},
                (("WWW-Authenticate", "Bearer"),),
            )

        if parsed.path == "/mcp":
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/projects":
            return self._send_json(200, {"ok": True, "projects": list_projects()})
        if parsed.path == "/api/threads":
            return self._send_json(
                200,
                list_threads(
                    project=qs.get("project", [""])[0],
                    query=qs.get("q", qs.get("query", [""]))[0],
                    limit=int(qs.get("limit", ["30"])[0]),
                    offset=int(qs.get("offset", ["0"])[0]),
                    include_archived=qs.get("include_archived", ["0"])[0] in ("1", "true", "yes"),
                ),
            )
        if parsed.path == "/api/search":
            res = search_chats(
                query=qs.get("q", qs.get("query", [""]))[0],
                project=qs.get("project", [""])[0],
                limit=int(qs.get("limit", ["25"])[0]),
            )
            return self._send_json(200 if res.get("ok") else 400, res)
        if parsed.path.startswith("/api/threads/"):
            tid = urllib.parse.unquote(parsed.path[len("/api/threads/"):]).strip("/")
            res = read_thread(
                thread_id=tid,
                limit=int(qs.get("messages", qs.get("limit", ["30"]))[0]),
                offset=int(qs.get("offset", ["0"])[0]),
                from_end=qs.get("from_end", ["1"])[0] not in ("0", "false", "no"),
                max_chars_per_message=int(qs.get("max_chars", ["4000"])[0]),
            )
            return self._send_json(200 if res.get("ok") else 404, res)

        body = render_html(tok)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        ok, tok = self._authed()
        if not ok:
            return self._send_json(401, {"ok": False, "error": "Unauthorized"}, (("WWW-Authenticate", "Bearer"),))
        parsed = urllib.parse.urlparse(self.path)
        try:
            raw = self._read_body()
        except ValueError as exc:
            return self._send_json(413, {"ok": False, "error": str(exc)})
        ctype = self.headers.get("Content-Type", "")

        if parsed.path == "/mcp":
            try:
                msg = json.loads(raw)
                method = msg["method"]
                params = msg.get("params") or {}
                if not isinstance(params, dict):
                    raise ValueError("params must be an object")
            except Exception:
                return self._send_json(400, {"error": {"code": -32700, "message": "Invalid JSON-RPC request"}})
            if "id" not in msg:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            out = handle_mcp(method, params)
            return self._send_json(200, {"jsonrpc": "2.0", "id": msg["id"], **out})

        if parsed.path.startswith("/api/threads/") and parsed.path.endswith("/send"):
            tid = urllib.parse.unquote(parsed.path[len("/api/threads/"):-len("/send")]).strip("/")
            try:
                data = json.loads(raw) if raw else {}
            except Exception:
                return self._send_json(400, {"ok": False, "error": "Invalid JSON"})
            message = (data.get("message") or data.get("prompt") or data.get("text") or "").strip()
            if not message:
                return self._send_json(400, {"ok": False, "error": "Missing message"})
            res = send_t3_message(thread_id=tid, message=message, wait=bool(data.get("wait", False)))
            return self._send_json(200 if res["ok"] else 500, res)

        if "application/json" in ctype or parsed.path == "/api/run":
            try:
                data = json.loads(raw) if raw else {}
            except Exception:
                return self._send_json(400, {"ok": False, "error": "Invalid JSON"})
            prompt = (data.get("prompt") or data.get("message") or data.get("text") or "").strip()
            if not prompt:
                return self._send_json(400, {"ok": False, "error": "Missing prompt"})
            res = run_t3_task(
                prompt=prompt,
                agent=data.get("agent", "claude"),
                project=data.get("project", ""),
                wait=bool(data.get("wait", False)),
            )
            return self._send_json(200 if res["ok"] else 500, res)

        form = urllib.parse.parse_qs(raw)
        prompt = form.get("prompt", [""])[0].strip()
        agent = form.get("agent", ["claude"])[0]
        project = form.get("project", [""])[0]
        wait = form.get("wait", ["0"])[0] == "1"
        if not prompt:
            body = render_html(tok, '<div class="box">Error: prompt is required.</div>')
        else:
            res = run_t3_task(prompt=prompt, agent=agent, project=project, wait=wait)
            body = render_html(tok, f'<div class="box">{html.escape(json.dumps(res, indent=2))}</div>')
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"t3-bridge listening on http://{HOST}:{PORT}", flush=True)
    srv.serve_forever()
