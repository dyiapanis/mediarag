"""Streamable-HTTP transport conformance (MCP 2026-07-28, latest).

Direct-run: python3 tests/test_http_protocol.py (exit 0 = all pass).
Spawns scripts/mcp_http_server.py on a free loopback port and drives the
transport per the spec: POST /mcp JSON in / JSON out, 202 for notifications,
-32700 on parse error, -32600 on batching, 405 (+Allow: POST) on GET/DELETE,
403 on foreign Host/Origin, 401 when BIBLIOTHEQUE_HTTP_TOKEN is enforced — plus
both protocol eras over the shared route() core.
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_MODERN = "2026-07-28"
_VER_KEY = "io.modelcontextprotocol/protocolVersion"


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class HttpServer:
    def __init__(self, token=None):
        self.port = _free_port()
        env = dict(os.environ, BIBLIOTHEQUE_HTTP_PORT=str(self.port))
        if token:
            env["BIBLIOTHEQUE_HTTP_TOKEN"] = token
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(_ROOT, "scripts", "mcp_http_server.py")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, cwd=_ROOT)
        for _ in range(300):  # readiness: cold engine import on CI can be slow
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.5).close()
                return
            except OSError:
                time.sleep(0.1)
        raise AssertionError("http server did not start")

    def post(self, payload, headers=None, raw=None):
        body = raw if raw is not None else json.dumps(payload).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp", data=body, method="POST",
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
                return resp.status, (json.loads(data) if data else None)
        except urllib.error.HTTPError as e:
            data = e.read()
            return e.code, (json.loads(data) if data else None)

    def get(self, path="/mcp", method="GET"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.headers.get("Allow")
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Allow")

    def close(self):
        self.proc.terminate()
        self.proc.wait(timeout=10)


def main():
    checks = []

    def check(label, ok):
        checks.append(ok)
        print(("PASS" if ok else "FAIL"), label)

    srv = HttpServer()
    try:
        # -- modern era over streamable-HTTP -----------------------------------
        st, d = srv.post({"jsonrpc": "2.0", "id": 10, "method": "server/discover",
                          "params": {"_meta": {_VER_KEY: _MODERN,
                                               "io.modelcontextprotocol/clientInfo": {"name": "probe", "version": "0"}}}})
        r = (d or {}).get("result", {})
        check("200 discover: resultType+supportedVersions+serverInfo",
              st == 200 and r.get("resultType") == "complete"
              and r.get("supportedVersions") == [_MODERN]
              and r.get("_meta", {}).get("io.modelcontextprotocol/serverInfo", {}).get("name") == "bibliotheque")

        st, d = srv.post({"jsonrpc": "2.0", "id": 11, "method": "tools/list",
                          "params": {"_meta": {_VER_KEY: _MODERN}}})
        r = (d or {}).get("result", {})
        check("modern tools/list: 5 tools + resultType + ttlMs",
              st == 200 and len(r.get("tools", [])) == 5
              and r.get("resultType") == "complete" and "ttlMs" in r)

        st, d = srv.post({"jsonrpc": "2.0", "id": 12, "method": "ping",
                          "params": {"_meta": {_VER_KEY: _MODERN}}})
        check("modern ping 200 {}", st == 200 and (d or {}).get("result") == {})

        st, d = srv.post({"jsonrpc": "2.0", "id": 13, "method": "tools/list",
                          "params": {"_meta": {_VER_KEY: "1900-01-01"}}})
        e = (d or {}).get("error", {})
        check("-32022 rides HTTP 200 with requested+supported",
              st == 200 and e.get("code") == -32022
              and e.get("data", {}).get("supported") == [_MODERN])

        # -- legacy era over the same endpoint ---------------------------------
        st, d = srv.post({"jsonrpc": "2.0", "id": 20, "method": "initialize",
                          "params": {"protocolVersion": "2024-11-05", "capabilities": {}}})
        r = (d or {}).get("result", {})
        check("legacy initialize echoes 2024-11-05",
              st == 200 and r.get("protocolVersion") == "2024-11-05" and "serverInfo" in r)

        st, d = srv.post({"jsonrpc": "2.0", "id": 21, "method": "tools/call",
                          "params": {"name": "bibliotheque_status", "arguments": {}}})
        r = (d or {}).get("result", {})
        check("legacy tools/call status: real engine roundtrip",
              st == 200 and r.get("content") and not r.get("isError"))

        # -- transport rules ----------------------------------------------------
        st, _ = srv.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        check("notification -> 202", st == 202)

        st, d = srv.post(None, raw=b"{not json")
        check("parse error -> 400 / -32700",
              st == 400 and (d or {}).get("error", {}).get("code") == -32700)

        st, d = srv.post([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
        check("batch -> 400 / -32600",
              st == 400 and (d or {}).get("error", {}).get("code") == -32600)

        st, allow = srv.get("/mcp", method="GET")
        check("GET /mcp -> 405 Allow: POST", st == 405 and allow == "POST")

        st, _ = srv.get("/mcp", method="DELETE")
        check("DELETE /mcp -> 405", st == 405)

        st, _ = srv.post({"jsonrpc": "2.0", "id": 30, "method": "ping"},
                         headers={"Host": "evil.example"})
        check("foreign Host -> 403", st == 403)

        st, _ = srv.post({"jsonrpc": "2.0", "id": 31, "method": "ping"},
                         headers={"Origin": "http://evil.example"})
        check("foreign Origin -> 403", st == 403)

        st, d = srv.post(None, raw=b"42")
        check("non-object body -> 400 / -32600",
              st == 400 and (d or {}).get("error", {}).get("code") == -32600)

        st, _ = srv.post(None, raw=b"{oops", headers={"Content-Type": "text/plain"})
        check("wrong Content-Type -> 415", st == 415)
    finally:
        srv.close()

    # -- token enforcement: non-loopback bind requires it, requests need it ----
    tsrv = HttpServer(token="sekrit")
    try:
        st, d = tsrv.post({"jsonrpc": "2.0", "id": 40, "method": "ping"})
        check("token set, missing auth -> 401",
              st == 401 and (d or {}).get("error", {}).get("code") == -32000)
        st, d = tsrv.post({"jsonrpc": "2.0", "id": 41, "method": "ping"},
                          headers={"Authorization": "Bearer sekrit"})
        check("token set, correct auth -> 200", st == 200 and (d or {}).get("result") == {})
    finally:
        tsrv.close()

    print(f"\n{sum(checks)}/{len(checks)} HTTP protocol checks pass")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
