"""Шифрование внутри туннеля: TLS 1.3 из стандартной библиотеки поверх HTTP-опроса.

Туннель (Cloudflare, opentunnel — любой) для этого канала лишь труба для
непрозрачных байтов: рукопожатие, шифры, защита от повторов — всё делает
OpenSSL, мы шифры не пишем. `ssl.MemoryBIO` даёт TLS без сокета, а байты
ходят двумя ногами обычного HTTP, который проходит через любой прокси:

  вверх  POST /api/tls/up?sid&off   тело — байты клиента, off — их смещение
  вниз   GET  /api/tls/down?sid&ack&wait   ответ — байты хоста с ack
                                          (длинный опрос; заголовок X-Luna-End)

Смещения как в TCP: повторный запрос после потерянного ответа ничего не
дублирует и не теряет. Хосту клиент доказывает себя не сертификатом, а
токеном устройства внутри TLS, а хост клиенту — сертификатом, чей отпечаток
лежит в ссылке сопряжения (SSH так же помнит ключи хостов). Подменить хост
посреди туннеля без этого ключа нельзя.

Поверх TLS — строки JSON. Клиент: hello, cmd, ping, bye. Хост: welcome | deny,
ev (лента из Hub, как у телефона, но хост толкает её сам), pong.
"""

from __future__ import annotations

import json
import socket
import ssl
import threading
import time

from .devices import _clean_name

MAX_LINE = 16 * 1024 * 1024
IDLE = 120.0         # сессия без единого обращения умирает
HELLO_WAIT = 25.0    # на рукопожатие и hello
MAX_SESSIONS = 16
PUMP_WAIT = 15.0
DOWN_MAX = 1 << 20   # байт за один ответ вниз
DOWN_CAP = 32 << 20  # не копим больше для пропавшего клиента
DEAD_KEEP = 30.0     # мёртвую сессию держим, чтобы клиент дочитал последнее слово
LONG_WAIT = 25.0


def server_context(cert_path, key_path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(str(cert_path), str(key_path))
    ctx.num_tickets = 0  # возобновлять сессии незачем: лишние сообщения после рукопожатия
    return ctx


def client_context() -> ssl.SSLContext:
    # Цепочку не проверяем: доверие — по отпечатку (Channel сверяет его сам,
    # до первого секретного байта).
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    return ctx


class Pipe:
    """Один конец TLS без сокета: шифротекст приходит и уходит снаружи."""

    def __init__(self, ctx: ssl.SSLContext, *, server: bool):
        self._in = ssl.MemoryBIO()
        self._out = ssl.MemoryBIO()
        self._obj = ctx.wrap_bio(self._in, self._out, server_side=server,
                                 server_hostname=None if server else "luna")
        self.lock = threading.RLock()
        self.handshaken = False
        self.closed = False
        self.error = ""
        self._rx = bytearray()

    def start(self) -> bytes:
        """Первый пролёт клиента (ClientHello)."""
        with self.lock:
            self._advance()
            return self._out.read()

    def receive(self, data: bytes) -> bytes:
        """Влить шифротекст; вернуть шифротекст, который надо отправить в ответ."""
        with self.lock:
            if data:
                self._in.write(data)
            self._advance()
            return self._out.read()

    def send(self, data: bytes) -> bytes:
        with self.lock:
            if self.closed or not self.handshaken:
                raise ConnectionError("канал не готов или закрыт")
            self._obj.write(data)
            return self._out.read()

    def close(self) -> bytes:
        with self.lock:
            if not self.closed and self.handshaken:
                try:
                    self._obj.unwrap()
                except (ssl.SSLError, OSError):
                    pass
            self.closed = True
            return self._out.read()

    def peer_der(self) -> bytes | None:
        with self.lock:
            return self._obj.getpeercert(binary_form=True)

    def lines(self) -> list:
        """Целые строки расшифрованного потока."""
        with self.lock:
            out = []
            while True:
                i = self._rx.find(b"\n")
                if i < 0:
                    break
                out.append(bytes(self._rx[:i]))
                del self._rx[:i + 1]
            if len(self._rx) > MAX_LINE:
                self.closed = True
                self.error = "слишком длинная строка"
            return out

    def _advance(self) -> None:
        if self.closed:
            return
        try:
            if not self.handshaken:
                self._obj.do_handshake()
                self.handshaken = True
            while True:
                chunk = self._obj.read(65536)
                if not chunk:
                    self.closed = True
                    return
                self._rx += chunk
        except ssl.SSLWantReadError:
            return
        except ssl.SSLZeroReturnError:
            self.closed = True
        except ssl.SSLError as exc:
            self.closed = True
            self.error = str(exc.reason or exc)


def frame(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, default=str) + "\n").encode("utf-8")


# --- хост ------------------------------------------------------------------------


class _Session:
    def __init__(self, sid: str, pipe: Pipe):
        self.sid = sid
        self.pipe = pipe
        now = time.monotonic()
        self.created = self.touched = now
        self.died = 0.0
        self.cond = threading.Condition()
        self.up_lock = threading.Lock()
        self.down = bytearray()
        self.down_base = 0
        self.up_off = 0
        self.state = "new"  # new → ready
        self.dead = False
        self.device: dict | None = None
        self.token = ""


class SecureHost:
    """Сессии шифрованного канала на стороне хоста (для сервера пульта)."""

    def __init__(self, ctx: ssl.SSLContext, hub, devices, *, clock=time.monotonic):
        self.ctx = ctx
        self.hub = hub
        self.devices = devices
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict = {}

    # --- то, что зовёт HTTP-сервер ----------------------------------------------

    def open(self) -> str | None:
        self._reap()
        with self._lock:
            if len(self._sessions) >= MAX_SESSIONS:
                return None
            sid = _token()
            self._sessions[sid] = _Session(sid, Pipe(self.ctx, server=True))
        return sid

    def up(self, sid: str, off: int, data: bytes):
        """("ok"|"gap", ожидаемое смещение) или None — сессии нет."""
        s = self._get(sid)
        if s is None:
            return None
        with s.up_lock:
            s.touched = self._clock()
            if s.dead:
                return ("ok", s.up_off + len(data))
            if off > s.up_off:
                return ("gap", s.up_off)
            data = data[s.up_off - off:]  # хвост, которого мы ещё не видели
            s.up_off += len(data)
            # Операция с TLS и постановка её байтов в очередь — под одним замком:
            # иначе записи двух потоков поменяются местами, а TLS такого не прощает.
            with s.pipe.lock:
                self._flush(s, s.pipe.receive(data))
            for line in s.pipe.lines():
                self._on_line(s, line)
            if s.pipe.closed and not s.dead:
                self._die(s)
            return ("ok", s.up_off)

    def down(self, sid: str, ack: int, wait: float):
        """(байты, смещение после них, закончилась ли сессия) или None."""
        s = self._get(sid)
        if s is None:
            return None
        with s.cond:
            s.touched = self._clock()
            if ack > s.down_base + len(s.down):
                return None  # клиент подтвердил то, чего мы не слали
            if ack > s.down_base:
                del s.down[:ack - s.down_base]
                s.down_base = ack
            if not s.down and not s.dead and wait > 0:
                s.cond.wait_for(lambda: s.down or s.dead, timeout=min(wait, LONG_WAIT))
            data = bytes(s.down[:DOWN_MAX])
            gone = s.dead and len(data) == len(s.down)
            return data, s.down_base + len(data), gone

    def sweep(self) -> None:
        """Отключить тех, чьё устройство отозвано (не ждать очередного круга ленты)."""
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            if s.state == "ready" and not s.dead and self.devices.check(s.token) is None:
                self._deny(s, "устройство отозвано")

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            self._die(s)

    def live(self) -> list:
        """Устройства с открытыми сессиями: [(id устройства, имя)]."""
        with self._lock:
            return [(s.device["id"], s.device["name"]) for s in self._sessions.values()
                    if s.state == "ready" and not s.dead and s.device]

    # --- внутреннее -------------------------------------------------------------

    def _get(self, sid: str):
        with self._lock:
            return self._sessions.get(sid)

    def _flush(self, s: _Session, out: bytes) -> None:
        if not out:
            return
        with s.cond:
            s.down += out
            if len(s.down) > DOWN_CAP:
                s.dead = True
            s.cond.notify_all()

    def _send(self, s: _Session, obj: dict) -> None:
        try:
            with s.pipe.lock:
                self._flush(s, s.pipe.send(frame(obj)))
        except (ConnectionError, ssl.SSLError, OSError):
            self._die(s)

    def _die(self, s: _Session) -> None:
        if s.dead:
            return
        with s.pipe.lock:
            out = s.pipe.close()
            with s.cond:
                s.down += out
                s.dead = True
                s.died = self._clock()
                s.cond.notify_all()

    def _deny(self, s: _Session, why: str) -> None:
        self._send(s, {"t": "deny", "why": why})
        self._die(s)

    def _reap(self) -> None:
        now = self._clock()
        with self._lock:
            sessions = list(self._sessions.values())
        for s in sessions:
            if s.dead:
                if now - s.died > DEAD_KEEP:
                    with self._lock:
                        self._sessions.pop(s.sid, None)
            elif now - s.touched > IDLE or (s.state == "new" and now - s.created > HELLO_WAIT):
                self._die(s)

    def _on_line(self, s: _Session, line: bytes) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            self._die(s)
            return
        kind = msg.get("t")
        if s.state == "new":
            if kind == "hello":
                self._hello(s, msg)
            else:
                self._deny(s, "ожидалось приветствие")
        elif kind == "cmd":
            cmd = msg.get("cmd")
            if isinstance(cmd, dict) and s.device is not None:
                self.hub.push({"type": "cmd", "cmd": cmd, "origin": s.device["id"]})
        elif kind == "ping":
            self._send(s, {"t": "pong"})
        elif kind == "bye":
            self._die(s)

    def _hello(self, s: _Session, msg: dict) -> None:
        if msg.get("v") != 1:
            self._deny(s, "версия протокола не та: обнови Луну на обеих сторонах")
            return
        pair = str(msg.get("pair") or "")
        token = str(msg.get("device") or "")
        if pair:
            token = self.devices.pair(pair, str(msg.get("name") or ""), kind="luna") or ""
            if not token:
                self._deny(s, "ссылка не подошла: истекла, уже использована или неверна — "
                              "сделай новую /pair")
                return
        dev = self.devices.check(token)
        if dev is None or dev.get("kind") != "luna":
            self._deny(s, "устройство не сопряжено или отозвано — нужна новая ссылка /pair")
            return
        s.device, s.token, s.state = dev, token, "ready"
        reply = {"t": "welcome", "v": 1, "id": dev["id"], "host": _host_name()}
        if pair:
            reply["device"] = token
        self._send(s, reply)
        threading.Thread(target=self._pump, args=(s,), name="luna-remote-pump",
                         daemon=True).start()

    def _pump(self, s: _Session) -> None:
        """Толкать ленту клиенту, пока сессия жива, а устройство не отозвано."""
        epoch, after, last = "", 0, None
        while not s.dead:
            if self.devices.check(s.token) is None:
                self._deny(s, "устройство отозвано")
                return
            self._reap()
            res = self.hub.since(epoch, after, wait=PUMP_WAIT, private=True)
            epoch, after = res["epoch"], res["seq"]
            if s.dead:
                return
            if res["items"] or res["reset"] or res["state"] != last:
                last = res["state"]
                self._send(s, {"t": "ev", **res})


def _token() -> str:
    import secrets

    return secrets.token_urlsafe(16)


def _host_name() -> str:
    return _clean_name(socket.gethostname())
