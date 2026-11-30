"""Bibliothèque MCP streamable-HTTP server — optional connect-only transport.

Implements the Streamable HTTP transport per MCP 2026-07-28 (latest) for the
stateless connect-only case: one /mcp endpoint, POST carries a single JSON-RPC
message, replies are application/json (stateless servers may always answer
JSON), notifications get 202, GET/DELETE get 405 (no listening stream, no
sessions — both optional in the spec), per-request _meta versioning drives the
same route() core the stdio server uses. Spec-strict status pins that only
apply to session/intermediary deployments (mirrored -32020 headers, 400/404
errors) are intentionally not implemented: shortcut: this endpoint is
loopback, connect-only, dual-era — tighten when advertising spec-complete.

Loopback by default; a non-loopback bind requires BIBLIOTHEQUE_HTTP_TOKEN
(Authorization: Bearer ***). Host/Origin headers are checked against the bind
host as a DNS-rebinding guard. stdlib-only, no new dependencies.
"""
import hmac
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_server_dir = os.path.dirname(os.path.abspath(__file__))
_repo_root = os.path.dirname(_server_dir)
sys.path.insert(0, _server_dir)
sys.path.insert(0, _repo_root)

import mcp_server as stdio  # noqa: E402  # same-dir module, found via sys.path

_MAX_BODY = 1 << 20  # same per-message cap the stdio loop applies
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class Handler(BaseHTTPRequestHandler):
    server_version = "bibliotheque-mcp/" + stdio.SERVER_INFO["version"]
    protocol_version = "HTTP/1.1"

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if status != 200:
            # error sent without draining the request body: keep-alive would
            # parse the unread remainder as the next request
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        if status != 202:
            self.close_connection = True
        self.end_headers()

    def _host_of(self, value):
        value = (value or "").lower()
        if value.startswith("["):
            end = value.find("]")  # IPv6 literal [::1]:8601; unbracketed -> reject
            return value[1:end] if end > 0 else "\x00malformed"
        return value.rsplit(":", 1)[0] if ":" in value else value

    def _guards_ok(self):
        allowed = {h for h in self.server.allowed_hosts if h}
        if self._host_of(self.headers.get("Host")) not in allowed:
            self._send_json({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32600, "message": "invalid Host"}}, status=403)
            return False
        origin = self.headers.get("Origin")
        if origin and self._host_of(origin.split("//", 1)[-1]) not in allowed:
            self._send_json({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32600, "message": "origin not allowed"}}, status=403)
            return False
        token = self.server.token
        if token and not hmac.compare_digest(self.headers.get("Authorization") or "", f"Bearer {token}"):
            self._send_json({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32000, "message": "unauthorized"}}, status=401)
            return False
        return True

    def do_POST(self):
        if self.path != "/mcp":
            self._send_empty(404)
            return
        if not self._guards_ok():
            return
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._send_json({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32600, "message": "Content-Type must be application/json"}},
                status=415)
            return
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            self._send_json({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32600, "message": "Content-Length required"}}, status=411)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= _MAX_BODY:
            self._send_empty(413)
            return
        try:
            req = json.loads(self.rfile.read(length) or b"null")
        except json.JSONDecodeError:
            self._send_json({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32700, "message": "Parse error"}}, status=400)
            return
        if not isinstance(req, dict):  # scalars and arrays both invalid: one message per POST
            self._send_json({"jsonrpc": "2.0", "id": None, "error": {
                "code": -32600, "message": "invalid request (single JSON-RPC message per POST)"}},
                status=400)
            return
        with self.server.route_lock:
            reply = self.server.route(req)
        if reply is None:
            self._send_empty(202)
        else:
            self._send_json(reply)

    def do_GET(self):
        self._method_not_allowed()

    def do_DELETE(self):
        self._method_not_allowed()

    def _method_not_allowed(self):
        if self.path != "/mcp":
            self._send_empty(404)
            return
        self.send_response(405)
        self.send_header("Allow", "POST")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        sys.stderr.write("[bibliotheque-http] %s\n" % (format % args))


class McpHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, route, token, allowed_hosts):
        super().__init__(addr, Handler)
        # one route at a time: same serialized profile as the stdio loop, keeps
        # the SQLite store's writer semantics identical across transports
        self.route_lock = threading.Lock()
        self.route = route
        self.token = token
        self.allowed_hosts = allowed_hosts


def main():
    if not stdio._bootstrap_env():
        return 1
    host = os.environ.get("BIBLIOTHEQUE_HTTP_HOST") or "127.0.0.1"
    port = int(os.environ.get("BIBLIOTHEQUE_HTTP_PORT", "8601"))
    token = os.environ.get("BIBLIOTHEQUE_HTTP_TOKEN", "")
    if host not in _LOOPBACK and not token:
        print("[bibliotheque] refusing non-loopback bind without BIBLIOTHEQUE_HTTP_TOKEN",
              file=sys.stderr)
        return 1

    table = stdio._table()
    schemas = [{"name": n, "description": d,
                "inputSchema": {"type": "object", "properties": p, "required": r}}
               for n, d, _, p, r in table]
    handlers = {n: h for n, _, h, _, _ in table}

    srv = McpHTTPServer((host, port), lambda req: stdio.route(req, schemas, handlers),
                        token, _LOOPBACK | {host})
    print(f"[bibliotheque-http] serving MCP 2026-07-28 on http://{host}:{port}/mcp",
          file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
