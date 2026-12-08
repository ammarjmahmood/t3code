"""Bearer-token HTTP front for `openkeylet mcp stdio`, limited to API calls."""
import hmac, json, os, subprocess, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = open(os.environ.get("TOKEN_FILE", "/run/secrets/token")).read().strip()
BIN = os.environ.get("OPENKEYLET_BIN", "openkeylet")
# Only these tools, and only these arguments. Anything else is refused, which
# keeps out file upload/save, insecure TLS, capture options and all other tools.
ALLOWED = {
    "items_search": {"query"},
    "http_send": {"item", "method", "url", "query", "headers", "body", "form",
                  "timeoutSeconds", "maxResponseBytes"},
}
MAX_BODY = 1024 * 1024
PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")


class Child:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc, self.next_id = None, 0

    def _write(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def _exchange(self, method, params):
        self.next_id += 1
        self._write({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        # A hung child is killed, so one bad request cannot wedge the gateway.
        timer = threading.Timer(90, self.proc.kill)
        timer.start()
        try:
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    raise RuntimeError("OpenKeylet stopped")
                msg = json.loads(line)
                if msg.get("id") == self.next_id and "method" not in msg:
                    return msg
        finally:
            timer.cancel()

    def _call(self, method, params):
        if self.proc is None or self.proc.poll() is not None:
            self.proc = subprocess.Popen([BIN, "mcp", "stdio"], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, text=True)
            self._exchange("initialize", {"protocolVersion": PROTOCOLS[0], "capabilities": {},
                                          "clientInfo": {"name": "okl-gateway", "version": "1"}})
            self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self._exchange(method, params)

    def tools(self):
        with self.lock:
            tools = self._call("tools/list", {})["result"]["tools"]
        out = []
        for tool in tools:
            keep = ALLOWED.get(tool["name"])
            if keep:
                schema = dict(tool["inputSchema"])
                schema["properties"] = {k: v for k, v in schema["properties"].items() if k in keep}
                schema.pop("$defs", None)
                tool = {k: v for k, v in tool.items() if k != "outputSchema"}
                out.append({**tool, "inputSchema": schema})
        return out

    def call(self, name, args):
        with self.lock:
            if name == "http_send":
                found = self._call("tools/call", {"name": "items_search", "arguments": {}})
                items = found["result"]["structuredContent"]["items"]
                # An item without a saved URL can be sent anywhere: fail closed.
                loose = [i["name"] for i in items
                         if not any(m.get("kind") == "url" and m.get("configured") for m in i.get("modules", []))]
                if loose:
                    return refusal("Refused: these enabled items have no saved service URL: " + ", ".join(loose))
                args = {**args, "followRedirects": False}
            reply = self._call("tools/call", {"name": name, "arguments": args})
        return {k: reply[k] for k in ("result", "error") if k in reply}


def refusal(text):
    return {"result": {"content": [{"type": "text", "text": text}], "isError": True}}


def error(code, text):
    return {"error": {"code": code, "message": text}}


CHILD = Child()


def handle(method, params):
    if method == "initialize":
        asked = params.get("protocolVersion")
        return {"result": {"protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "openkeylet-gateway", "version": "1"}}}
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"tools": CHILD.tools()}}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if name not in ALLOWED or not isinstance(args, dict):
            return error(-32602, "Tool not available through this gateway")
        extra = sorted(set(args) - ALLOWED[name])
        if extra:
            return refusal("Refused: arguments not allowed through this gateway: " + ", ".join(extra))
        return CHILD.call(name, args)
    return error(-32601, "Method not found")


class Handler(BaseHTTPRequestHandler):
    timeout = 30

    def reply(self, status, body=None, headers=()):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        if data:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        got = self.headers.get("Authorization", "").encode("latin-1")
        if hmac.compare_digest(got, ("Bearer " + TOKEN).encode()):
            return True
        self.close_connection = True
        self.reply(401, {"error": "unauthorized"}, [("WWW-Authenticate", "Bearer")])
        return False

    def do_GET(self):
        if self.authorized():
            self.reply(405, headers=[("Allow", "POST")])

    do_DELETE = do_GET

    def do_POST(self):
        if not self.authorized():
            return
        try:
            size = int(self.headers.get("Content-Length", ""))
            if self.path != "/mcp" or not 0 < size <= MAX_BODY:
                raise ValueError
            msg = json.loads(self.rfile.read(size))
            method, params = msg["method"], msg.get("params") or {}
            if not isinstance(params, dict):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            self.close_connection = True
            return self.reply(400, {"error": "bad request"})
        if "id" not in msg:
            return self.reply(202)
        try:
            out = handle(method, params)
        except Exception as exc:
            print("gateway error:", type(exc).__name__, file=sys.stderr, flush=True)
            out = error(-32603, "Internal error")
        if method == "tools/call":
            print("call", str(params.get("name"))[:40], flush=True)
        self.reply(200, {"jsonrpc": "2.0", "id": msg["id"], **out})

    def log_message(self, *args):
        pass


if len(TOKEN) < 32:
    sys.exit("token too short")
ThreadingHTTPServer(("0.0.0.0", 8787), Handler).serve_forever()
