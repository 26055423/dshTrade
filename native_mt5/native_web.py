#!/usr/bin/env python3
"""Local native MT5 login page (shared session manager).

The page only resolves a server name to its verified native TCP address and
lets the user sign in with their own MT5 login and password.  Passwords are
used once for the native login, never written to disk, never logged, and
never included in a response.

Since the gateway integration this module is only the HTTP/static layer.  The
native connection is owned by ``NativeSessionManager`` shared with the 18765
WebSocket endpoint; ``native_gateway.py`` is the production entry point.
Running ``python native_web.py --port 18910`` delegates to that gateway so both
endpoints share one session.

Run:
    python native_gateway.py --login-port 18910 --ws-port 18765
Then open http://127.0.0.1:18910/
"""
from __future__ import annotations

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mt5native import MT5ProtocolError  # noqa: E402

WEB_ROOT = ROOT / "web"
DEFAULT_SERVERS = ROOT / "native_servers.json"
MAX_BODY = 4096

OPTIONAL_SERVER_FIELDS = (
    "default_symbol",
    "account_mode",
    "margin_mode",
    "account_currency",
    "server_offset_sec",
)

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def load_servers(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data.get("servers") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SystemExit("服务器映射文件没有 servers 列表")
    servers: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("id") or "").strip()
        server = str(row.get("server") or "").strip()
        host = str(row.get("host") or "").strip()
        port = row.get("port")
        label = str(row.get("label") or server).strip()
        if not sid or not server or not host or sid in servers:
            raise SystemExit("服务器映射项不完整或 id 重复")
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise SystemExit("服务器映射端口不合法")
        try:
            profile = str(row.get("profile") or "native_profile.json")
            (ROOT / profile).resolve().relative_to(ROOT)
        except ValueError:
            raise SystemExit("服务器 profile 必须位于 native_mt5 目录内")
        entry = {
            "id": sid,
            "label": label,
            "server": server,
            "host": host,
            "port": port,
            "profile": profile,
        }
        for name in OPTIONAL_SERVER_FIELDS:
            if name in row and row[name] is not None:
                entry[name] = row[name]
        servers[sid] = entry
    if not servers:
        raise SystemExit("服务器映射为空")
    return servers


def public_server(row: dict) -> dict:
    return {
        "id": row["id"],
        "label": row["label"],
        "server": row["server"],
        "address": f"{row['host']}:{row['port']}",
    }


def login_error(error: BaseException) -> str:
    text = str(error)
    match = re.search(r"authentication rejected with status (\d+)", text)
    if match:
        return f"券商拒绝了登录（状态码 {match.group(1)}）。请检查账号、密码和服务器。"
    if "server identity" in text:
        return "服务器身份校验失败，请稍后由维护者核对服务器映射。"
    if "server build" in text:
        return "服务器版本与映射不一致，请稍后由维护者核对服务器映射。"
    return "原生 MT5 连接失败：" + text


def _scrub(text: str, secret: str) -> str:
    text = str(text)
    if secret and secret in text:
        text = text.replace(secret, "***")
    return text


class Handler(BaseHTTPRequestHandler):
    server_version = "NativeMT5Login/2.0"
    protocol_version = "HTTP/1.1"
    manager = None
    pairing_provider = None
    allowed_origins: frozenset[str] = frozenset()
    port: int = 18910

    def log_message(self, fmt, *args):  # no password or token ever enters the log
        return

    def _window_origins(self) -> set[str]:
        return {
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
        }

    def _cors_origin(self) -> str:
        origin = self.headers.get("Origin", "")
        if origin and origin in (set(self.allowed_origins) | self._window_origins()):
            return origin
        return ""

    def _common_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        cors = self._cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")

    def _send(self, status: int, body: bytes | dict,
              content_type: str = "application/json; charset=utf-8") -> None:
        if isinstance(body, dict):
            payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        else:
            payload = body
        self.send_response(status)
        self._common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _token(self) -> str:
        value = self.headers.get("Authorization", "")
        prefix = "Bearer "
        return value[len(prefix):].strip() if value.startswith(prefix) else ""

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return origin in (set(self.allowed_origins) | self._window_origins())

    def _pairing_view(self) -> dict | None:
        provider = self.pairing_provider
        if provider is None:
            return None
        summary = getattr(provider, "summary", None)
        if not callable(summary):
            return None
        try:
            value = summary()
        except Exception:
            return None
        return value if isinstance(value, dict) else None

    def _session_payload(self, snapshot) -> dict:
        payload = dict(snapshot) if isinstance(snapshot, dict) else {}
        pairing = self._pairing_view()
        if pairing is not None:
            payload["pairing"] = pairing
        return payload

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/servers":
            self._send(200, {"ok": True, "servers": self.public_servers})
            return
        if path == "/api/state":
            manager = self.manager
            assert manager is not None
            try:
                session = manager.state(self._token())
            except KeyError as error:
                self._send(401, {"ok": False, "error": str(error.args[0])})
                return
            try:
                snapshot = session.snapshot()
            except Exception:
                self._send(500, {"ok": False, "error": "无法读取原生会话快照"})
                return
            self._send(200, {"ok": True, "session": self._session_payload(snapshot)})
            return
        if path == "/api/health":
            pairing = self._pairing_view()
            self._send(200, {
                "ok": True,
                "service": "native-mt5-login",
                "gateway": pairing is not None,
            })
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        item = STATIC_FILES.get(path)
        if not item:
            self._send(404, {"ok": False, "error": "not found"})
            return
        name, content_type = item
        try:
            payload = (WEB_ROOT / name).read_bytes()
        except OSError:
            self._send(500, {"ok": False, "error": "页面资源缺失"})
            return
        self._send(200, payload, content_type)

    def do_OPTIONS(self):
        if not self._cors_origin():
            self._send(403, {"ok": False, "error": "origin not allowed"})
            return
        self.send_response(204)
        self._common_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        if self.headers.get("Access-Control-Request-Private-Network", "").lower() == "true":
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self._same_origin():
            self._send(403, {"ok": False, "error": "不接受跨来源请求"})
            return
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("application/json"):
            self._send(415, {"ok": False, "error": "Content-Type 必须是 application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._send(400, {"ok": False, "error": "请求体为空或过大"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send(400, {"ok": False, "error": "请求体不是合法 JSON"})
            return
        if not isinstance(payload, dict):
            self._send(400, {"ok": False, "error": "请求体必须是对象"})
            return
        manager = self.manager
        assert manager is not None
        if path == "/api/connect":
            password = str(payload.get("password") or "")
            try:
                login = str(payload.get("login") or "").strip()
                session_token, snapshot = manager.connect(
                    str(payload.get("serverId") or ""), login, password
                )
            except ValueError as error:
                self._send(400, {"ok": False, "error": str(error)})
                return
            except MT5ProtocolError as error:
                self._send(502, {"ok": False, "error": login_error(error)})
                return
            except Exception as error:
                self._send(502, {
                    "ok": False,
                    "error": "原生 MT5 连接失败：" + _scrub(str(error), password),
                })
                return
            self._send(200, {
                "ok": True,
                "token": session_token,
                "session": self._session_payload(snapshot),
            })
            return
        if path == "/api/disconnect":
            try:
                manager.disconnect(self._token())
            except KeyError as error:
                self._send(401, {"ok": False, "error": str(error.args[0])})
                return
            self._send(200, {"ok": True})
            return
        self._send(404, {"ok": False, "error": "not found"})


# public_servers is set as a class attribute by create_http_server / tests
Handler.public_servers = []


def create_http_server(port: int, manager, pairing_provider=None,
                       public_servers: list[dict] | None = None,
                       allowed_origins: object = None):
    """Create a ThreadingHTTPServer bound to IPv4 loopback.

    A per-server handler subclass keeps the manager/pairing bindings local to
    this gateway instance (important for tests that run more than one server).
    """

    class BoundHandler(Handler):
        pass

    BoundHandler.manager = manager
    BoundHandler.pairing_provider = pairing_provider
    BoundHandler.public_servers = list(public_servers or [])
    server = ThreadingHTTPServer(("127.0.0.1", int(port)), BoundHandler)
    server.daemon_threads = True
    BoundHandler.port = int(server.server_address[1])
    try:
        extra = {str(origin) for origin in (allowed_origins or ())}
    except TypeError:
        extra = set()
    origin_port = BoundHandler.port
    BoundHandler.allowed_origins = frozenset(extra | {
        f"http://127.0.0.1:{origin_port}",
        f"http://localhost:{origin_port}",
    })
    return server


def main(argv=None) -> int:
    import native_gateway  # lazy: native_gateway imports this module lazily too

    return native_gateway.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
