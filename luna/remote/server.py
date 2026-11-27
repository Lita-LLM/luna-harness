"""HTTP-сервер пульта: страница для телефона и маленький API.

Только стандартная библиотека (ThreadingHTTPServer). Токен устройства
ходит заголовком Authorization, не cookie: чужая страница не отправит
запрос от имени телефона, а смена DNS-имени (rebinding) ничего не даёт.
Без режима «локальная сеть» отвечаем только себе (127.0.0.1) — туннели
подключаются оттуда же.
"""

from __future__ import annotations

import ipaddress
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

WEB = Path(__file__).with_name("web")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
MAX_BODY = 4 * 1024 * 1024
MAX_WAIT = 25.0
# Действия телефона, которые узел примет; остальное — 400.
ACTIONS = ("say", "guard", "answer", "interrupt", "mode")


class RemoteServer:
    def __init__(self, hub, devices, *, port: int = 0, lan: bool = False):
        self.hub = hub
        self.devices = devices
        self.lan = lan
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._httpd is not None

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        host = "0.0.0.0" if self.lan else "127.0.0.1"
        handler = type("Handler", (_Handler,), {"remote": self})
        try:
            httpd = ThreadingHTTPServer((host, self.port), handler)
        except OSError:
            # Порт занят — любой свободный; телефону это лишь новая ссылка.
            httpd = ThreadingHTTPServer((host, 0), handler)
        httpd.daemon_threads = True
        self._httpd = httpd
        self.port = httpd.server_address[1]
        self._thread = threading.Thread(target=httpd.serve_forever, name="luna-remote",
                                        kwargs={"poll_interval": 0.5}, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except OSError:
                pass

    def restart(self, *, lan: bool) -> int:
        self.stop()
        self.lan = lan
        return self.start()


class _Handler(BaseHTTPRequestHandler):
    remote: RemoteServer
    server_version = "Luna"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # noqa: ARG002 — в терминал чата не пишем
        return

    # --- маршруты ---------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        if not self._allowed():
            return
        url = urlsplit(self.path)
        if url.path in STATIC:
            name, ctype = STATIC[url.path]
            try:
                body = (WEB / name).read_bytes()
            except OSError:
                self._send(404, b"not found", "text/plain")
                return
            self._send(200, body, ctype)
        elif url.path == "/api/info":
            self._json(200, {"luna": 1})
        elif url.path == "/api/events":
            if self._device() is None:
                return
            q = parse_qs(url.query)
            try:
                after = int((q.get("after") or ["0"])[0])
                wait = min(MAX_WAIT, max(0.0, float((q.get("wait") or ["0"])[0])))
            except ValueError:
                self._json(400, {"error": "bad query"})
                return
            epoch = (q.get("epoch") or [""])[0]
            self._json(200, self.remote.hub.since(epoch, after, wait))
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if not self._allowed():
            return
        body = self._body()
        if body is None:
            return
        path = urlsplit(self.path).path
        if path == "/api/pair":
            token = self.remote.devices.pair(str(body.get("token", "")),
                                             str(body.get("name", "")))
            if token is None:
                self._json(403, {"error": "ссылка не подошла: истекла, уже использована "
                                          "или неверна — сделай новую /pair"})
            else:
                self._json(200, {"token": token})
        elif path == "/api/send":
            if self._device() is None:
                return
            if body.get("type") not in ACTIONS:
                self._json(400, {"error": "unknown action"})
                return
            self.remote.hub.push(body)
            self._json(200, {"ok": True})
        elif path == "/api/bye":
            dev = self._device()
            if dev is None:
                return
            self.remote.devices.revoke(dev["id"])
            self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "not found"})

    # --- помощники --------------------------------------------------------------

    def _allowed(self) -> bool:
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            ip = None
        if self.remote.lan or (ip is not None and ip.is_loopback):
            return True
        self._send(403, "Пульт Луны открыт только для туннеля. Для локальной сети — "
                        "/pair lan.".encode("utf-8"), "text/plain; charset=utf-8")
        return False

    def _device(self) -> dict | None:
        auth = self.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        dev = self.remote.devices.check(token)
        if dev is None:
            self._json(401, {"error": "устройство не сопряжено или отозвано"})
        return dev

    def _body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self._json(413, {"error": "too large"})
            return None
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self._json(400, {"error": "bad json"})
            return None
        return data

    def _json(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; "
                             "frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
