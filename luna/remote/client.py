"""Луна-клиент: чужая сессия в родном экране, по шифрованному каналу.

`RemoteSource` — тот же интерфейс источника, что у настоящего агента
(start / poll / handle_command / has_pending), поэтому ChatApp рисует всё
сам, ничего не зная про сеть: события хоста приходят в poll, а команды
человека уходят хосту. Канал — secure.py (TLS 1.3 внутри туннеля); хосту
клиент верит только по отпечатку сертификата из ссылки сопряжения.
"""

from __future__ import annotations

import hmac
import http.client
import json
import os
import queue
import socket
import ssl
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import secure
from .certs import der_fingerprint

UA = "luna-harness"
RETRIES = 8  # обрывов подряд на одной ноге, дальше канал считается мёртвым


class ConnectError(Exception):
    """Не подключились; текст — по-человечески. fatal — повторять бессмысленно."""

    def __init__(self, text: str, fatal: bool = False):
        super().__init__(text)
        self.fatal = fatal


def parse_link(text: str) -> tuple:
    """(адрес, одноразовый токен, отпечаток) из ссылки, которую показал /pair."""
    url = urlsplit(text.strip())
    if url.scheme not in ("http", "https") or not url.netloc:
        raise ConnectError("Это не ссылка: нужна та, что показал /pair на хосте "
                           "(https://…/#pair=…&fp=…).", fatal=True)
    frag = parse_qs(url.fragment)
    return (url.scheme + "://" + url.netloc, (frag.get("pair") or [""])[0],
            (frag.get("fp") or [""])[0])


class HostStore:
    """Хосты, к которым Луна сопряжена: адрес, отпечаток, токен устройства."""

    def __init__(self, directory: Path | str):
        self.path = Path(directory) / "hosts.json"
        self._lock = threading.Lock()

    def all(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            hosts = data.get("hosts") if isinstance(data, dict) else None
            return {k: v for k, v in (hosts or {}).items() if isinstance(v, dict)}
        except (OSError, ValueError):
            return {}

    def get(self, name: str) -> dict | None:
        return self.all().get(name)

    def put(self, name: str, **fields) -> None:
        with self._lock:
            hosts = self.all()
            hosts[name] = {**hosts.get(name, {}), **fields}
            self._write(hosts)

    def forget(self, name: str) -> bool:
        with self._lock:
            hosts = self.all()
            if name not in hosts:
                return False
            del hosts[name]
            self._write(hosts)
            return True

    def unique(self, wanted: str) -> str:
        names = self.all()
        name, n = wanted, 2
        while name in names:
            name, n = wanted + "-" + str(n), n + 1
        return name

    def _write(self, hosts: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"hosts": hosts}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)


class _Http:
    """Одно постоянное соединение с хостом (или туннелем); сбой — пересоздаём."""

    def __init__(self, base: str, timeout: float):
        url = urlsplit(base)
        self.https = url.scheme == "https"
        self.host = url.hostname or ""
        self.port = url.port or (443 if self.https else 80)
        self.timeout = timeout
        self.conn = None

    def request(self, method: str, path: str, body: bytes | None = None,
                headers: dict | None = None):
        head = {"User-Agent": UA, **(headers or {})}
        for attempt in (0, 1):
            try:
                if self.conn is None:
                    if self.https:
                        self.conn = http.client.HTTPSConnection(
                            self.host, self.port, timeout=self.timeout,
                            context=ssl.create_default_context())
                    else:
                        self.conn = http.client.HTTPConnection(self.host, self.port,
                                                               timeout=self.timeout)
                    self.conn.connect()
                    try:
                        self.conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                self.conn.request(method, path, body=body, headers=head)
                resp = self.conn.getresponse()
                return resp.status, resp, resp.read()
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt:  # устаревшее keep-alive лечится одним повтором; остальное — наверх
                    raise
        raise OSError("unreachable")

    def close(self) -> None:
        conn, self.conn = self.conn, None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


class Channel:
    """Один шифрованный сеанс: две ноги HTTP, TLS между ними, сверка отпечатка."""

    def __init__(self, base: str, fp: str):
        self.base, self.fp = base, fp
        self.pipe = secure.Pipe(secure.client_context(), server=False)
        self.cond = threading.Condition()
        self.out = bytearray()
        self.out_base = 0
        self.lines: queue.Queue = queue.Queue()
        self.ready = threading.Event()   # рукопожатие прошло и отпечаток совпал
        self.dead = threading.Event()
        self.error = ""
        self.clean = False               # закрыто хостом по-хорошему (после deny, bye)
        self.sid = ""
        self._pinned = False

    # --- жизнь канала -----------------------------------------------------------

    def open(self) -> None:
        http_ = _Http(self.base, 20)
        try:
            status, _resp, body = http_.request("POST", "/api/tls/open", b"")
        except (http.client.HTTPException, OSError) as exc:
            raise ConnectError("Не достучался до хоста " + self.base + ": " + _why(exc)
                               + ". Туннель мог перезапуститься — возьми свежую ссылку из /pair "
                               "или адрес через --url.") from exc
        finally:
            http_.close()
        if status == 404 or status == 400:
            raise ConnectError("На этом адресе нет шифрованного канала Луны — адрес устарел, "
                               "это не Луна или хост старой версии.", fatal=True)
        if status != 200:
            raise ConnectError("Хост ответил " + str(status) + " на открытие канала.")
        try:
            self.sid = str(json.loads(body)["sid"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ConnectError("Хост ответил не по-лунному — это точно Луна?", fatal=True) from exc
        with self.pipe.lock:
            self._queue(self.pipe.start())
        for target in (self._up_loop, self._down_loop):
            threading.Thread(target=target, name="luna-channel", daemon=True).start()

    def send(self, obj: dict) -> None:
        if not self._pinned or self.dead.is_set():
            raise ConnectionError("канала нет")
        with self.pipe.lock:  # запись в TLS и очередь — одним куском, порядок важен
            self._queue(self.pipe.send(secure.frame(obj)))

    def close(self) -> None:
        if not self.dead.is_set():
            try:
                self.send({"t": "bye"})
                with self.pipe.lock:
                    self._queue(self.pipe.close())
                with self.cond:  # дать ногам дослать прощание
                    self.cond.wait_for(lambda: not self.out, timeout=1.5)
            except (ConnectionError, ssl.SSLError, OSError):
                pass
        self.fail("", clean=True)

    def fail(self, text: str, clean: bool = False) -> None:
        if not self.error and text:
            self.error = text
        self.clean = self.clean or clean
        self.dead.set()
        with self.cond:
            self.cond.notify_all()

    # --- ноги ---------------------------------------------------------------------

    def _queue(self, data: bytes) -> None:
        if data:
            with self.cond:
                self.out += data
                self.cond.notify_all()

    def _up_loop(self) -> None:
        http_ = _Http(self.base, 30)
        fails = 0
        try:
            while not self.dead.is_set():
                with self.cond:
                    self.cond.wait_for(lambda: self.out or self.dead.is_set(), timeout=1.0)
                    if self.dead.is_set() and not self.out:
                        break
                    chunk, off = bytes(self.out[:secure.DOWN_MAX]), self.out_base
                if not chunk:
                    continue
                try:
                    status, _resp, body = http_.request(
                        "POST", "/api/tls/up?sid=" + quote(self.sid) + "&off=" + str(off),
                        chunk, {"Content-Type": "application/octet-stream"})
                except (http.client.HTTPException, OSError) as exc:
                    fails += 1
                    if fails > RETRIES:
                        self.fail("связь с хостом оборвалась: " + _why(exc))
                        return
                    time.sleep(min(0.4 * fails, 4.0))
                    continue
                fails = 0
                if status in (200, 409):
                    try:
                        ack = int(json.loads(body)["ack"])
                    except (ValueError, KeyError, TypeError):
                        self.fail("хост ответил непонятно")
                        return
                    with self.cond:
                        n = ack - self.out_base
                        if n < 0 or n > len(self.out) or (status == 409 and n == 0):
                            self.fail("потеряна синхронизация канала")
                            return
                        del self.out[:n]
                        self.out_base = ack
                        self.cond.notify_all()
                elif status in (404, 410):
                    self.fail("хост закрыл канал")
                    return
                else:
                    self.fail("хост ответил " + str(status))
                    return
        finally:
            http_.close()

    def _down_loop(self) -> None:
        http_ = _Http(self.base, 50)
        ack, fails = 0, 0
        try:
            while not self.dead.is_set():
                try:
                    status, resp, body = http_.request(
                        "GET", "/api/tls/down?sid=" + quote(self.sid) + "&ack=" + str(ack)
                        + "&wait=20")
                except (http.client.HTTPException, OSError) as exc:
                    fails += 1
                    if fails > RETRIES:
                        self.fail("связь с хостом оборвалась: " + _why(exc))
                        return
                    time.sleep(min(0.4 * fails, 4.0))
                    continue
                fails = 0
                if status == 200:
                    try:
                        end = int(resp.getheader("X-Luna-End"))
                    except (TypeError, ValueError):
                        self.fail("хост ответил непонятно")
                        return
                    if end - len(body) != ack:
                        self.fail("потеряна синхронизация канала")
                        return
                    if body:
                        ack = end
                        self._receive(body)
                elif status == 410:
                    self.fail("хост закрыл канал", clean=True)
                    return
                else:
                    self.fail("хост закрыл канал" if status == 404
                              else "хост ответил " + str(status))
                    return
        finally:
            http_.close()

    def _receive(self, body: bytes) -> None:
        with self.pipe.lock:
            self._queue(self.pipe.receive(body))
        if self.pipe.handshaken and not self._pinned and not self.dead.is_set():
            self._pin()
        for line in self.pipe.lines():
            self.lines.put(line)
        if self.pipe.closed:
            self.fail(self.pipe.error, clean=not self.pipe.error)

    def _pin(self) -> None:
        der = self.pipe.peer_der()
        if not der or not self.fp or not hmac.compare_digest(der_fingerprint(der), self.fp):
            self.fail("Отпечаток сертификата хоста не совпал со ссылкой: там не тот хост или "
                      "кто-то подменяет канал. Ничего не отправлено. Возьми свежую ссылку из "
                      "/pair на самом хосте.")
            self.clean = False
            return
        self._pinned = True
        self.ready.set()


def _why(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return text[:160]


def _recv(channel: Channel, timeout: float) -> dict | None:
    """Следующее сообщение хоста; None — тишина или канал закрыт без слов."""
    end = time.monotonic() + timeout
    while True:
        try:
            line = channel.lines.get(timeout=0.2)
        except queue.Empty:
            if channel.dead.is_set() or time.monotonic() > end:
                return None
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            return msg


class RemoteSource:
    """Источник событий чата, живущий на хосте (интерфейс как у AgentSource)."""

    is_remote = True

    def __init__(self, store: HostStore, base: str, fp: str, *, name: str = "",
                 device: str = "", pair: str = ""):
        self.store = store
        self.base, self.fp = base, fp
        self.name = name
        self.device = device
        self._pair = pair
        self.host_name = ""
        self.device_id = ""
        self.channel: Channel | None = None
        self._events: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._last_state: dict | None = None

    # --- подключение --------------------------------------------------------------

    def connect(self, timeout: float = 30.0) -> str:
        """Рукопожатие, сверка отпечатка, вход. Возвращает имя хоста."""
        if not self.fp:
            raise ConnectError("В ссылке нет отпечатка хоста — без него канал не защитить. "
                               "Нужна ссылка из /pair обновлённой Луны на хосте.", fatal=True)
        channel = Channel(self.base, self.fp)
        channel.open()
        end = time.monotonic() + timeout
        while not channel.ready.wait(0.2):
            if channel.dead.is_set() or time.monotonic() > end:
                err = channel.error or "хост не ответил на рукопожатие"
                channel.fail("", clean=True)
                raise ConnectError(err, fatal=bool(channel.error and "Отпечаток" in err))
        hello = {"t": "hello", "v": 1, "name": socket.gethostname() + " (Луна)"}
        if self._pair:
            hello["pair"] = self._pair
        else:
            hello["device"] = self.device
        try:
            channel.send(hello)
        except (ConnectionError, ssl.SSLError, OSError) as exc:
            channel.fail("", clean=True)
            raise ConnectError("Канал закрылся до приветствия: " + _why(exc)) from exc
        msg = _recv(channel, timeout)
        if msg is None:
            err = channel.error or "хост не ответил на приветствие"
            channel.fail("", clean=True)
            raise ConnectError(err)
        if msg.get("t") == "deny":
            channel.fail("", clean=True)
            raise ConnectError(str(msg.get("why") or "хост отказал"), fatal=True)
        if msg.get("t") != "welcome":
            channel.fail("", clean=True)
            raise ConnectError("Хост ответил не по-лунному.", fatal=True)
        self.channel = channel
        self.device_id = str(msg.get("id") or "")
        self.host_name = str(msg.get("host") or "хост")
        if self._pair:
            self.device = str(msg.get("device") or "")
            self._pair = ""
            if not self.name:
                self.name = self.store.unique(self.host_name)
            self.store.put(self.name, url=self.base, fp=self.fp, device=self.device,
                           host=self.host_name, added=time.time())
        else:
            self.store.put(self.name or self.host_name, url=self.base, seen=time.time())
        return self.host_name

    # --- интерфейс источника (его зовёт ChatApp) --------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="luna-remote-client",
                                            daemon=True)
            self._thread.start()

    def has_pending(self) -> bool:
        return not self._events.empty()

    def poll(self, now: float | None = None) -> list:  # noqa: ARG002 — интерфейс как у AgentSource
        out = []
        while True:
            try:
                out.append(self._events.get_nowait())
            except queue.Empty:
                return out

    def handle_command(self, cmd: dict) -> None:
        channel = self.channel
        try:
            if channel is None:
                raise ConnectionError("нет связи")
            channel.send({"t": "cmd", "cmd": cmd})
        except (ConnectionError, ssl.SSLError, OSError):
            self._notice("warn", "Нет связи с хостом — команда не ушла. Луна переподключается.")

    def set_journal(self, journal) -> None:  # noqa: ARG002 — журнал живёт на хосте
        return

    def close(self) -> None:
        self._closed = True
        channel, self.channel = self.channel, None
        if channel is not None:
            channel.close()

    # --- фоновое чтение ----------------------------------------------------------------

    def _notice(self, level: str, text: str) -> None:
        self._events.put({"type": "notice", "level": level, "ts": time.time(), "text": text})

    def _run(self) -> None:
        backoff, lost = 2.0, False
        while not self._closed:
            channel = self.channel
            if channel is None:
                try:
                    self.connect(timeout=20.0)
                except ConnectError as exc:
                    if exc.fatal:
                        self._events.put({"type": "remote.state", "online": False})
                        self._notice("error", "Хост не пускает: " + str(exc))
                        return
                    if not lost:
                        lost = True
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
                backoff, lost = 2.0, False
                self._notice("info", "Связь с хостом восстановлена.")
                continue
            try:
                line = channel.lines.get(timeout=1.0)
            except queue.Empty:
                if channel.dead.is_set():
                    self.channel = None
                    self._last_state = None
                    self._events.put({"type": "remote.state", "online": False})
                    self._notice("warn", "Связь с хостом потеряна"
                                 + (": " + channel.error if channel.error else "")
                                 + " — переподключаюсь…")
                    if channel.error and "Отпечаток" in channel.error:
                        return
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                self._handle(msg)

    def _handle(self, msg: dict) -> None:
        kind = msg.get("t")
        if kind == "ev":
            reset = bool(msg.get("reset"))
            if reset:
                self._events.put({"type": "remote.reset"})
            for item in msg.get("items") or []:
                if not isinstance(item, dict) or not isinstance(item.get("data"), dict):
                    continue
                if item.get("kind") == "event":
                    self._events.put(item["data"])
                elif item.get("kind") == "ui":
                    self._events.put({"type": "remote.ui", "ui": item["data"]})
                elif item.get("kind") == "command":
                    if item.get("origin") and item.get("origin") == self.device_id:
                        continue  # своё сообщение хост пересылает обратно — оно уже в ленте
                    self._events.put({"type": "remote.command", "cmd": item["data"]})
            if reset:
                self._events.put({"type": "remote.live"})
            state = msg.get("state") or {}
            if state != self._last_state:
                self._last_state = dict(state)
                self._events.put({"type": "remote.state", "online": True, **state})
        elif kind == "deny":
            self._notice("error", "Хост закрыл доступ: " + str(msg.get("why") or ""))


# --- команда `luna connect` -----------------------------------------------------------


def run_connect(args: list) -> int:
    """luna connect [ссылка | имя] [--name Х] [--url НОВЫЙ] | --list | --forget имя."""
    from ..core.paths import DataDir

    store = HostStore(DataDir().root / "remote")
    target, name, new_url, forget, listing = "", "", "", "", False
    it = iter(args)
    for arg in it:
        if arg == "--name":
            name = next(it, "")
        elif arg == "--url":
            new_url = next(it, "")
        elif arg == "--forget":
            forget = next(it, "")
        elif arg in ("--list", "-l"):
            listing = True
        elif not target:
            target = arg
    hosts = store.all()
    if forget:
        print("Забыла «" + forget + "»." if store.forget(forget) else "Такого хоста нет: " + forget)
        return 0
    if listing or (not target and len(hosts) != 1):
        if not hosts:
            print("Сопряжённых хостов нет. На хосте набери /pair, а тут: luna connect <ссылка>")
        for key, rec in hosts.items():
            print(key + " — " + str(rec.get("url", "")) + " (" + str(rec.get("host", "")) + ")")
        if hosts and not listing:
            print("Подключиться: luna connect <имя>")
        return 0
    try:
        if not target:
            target = next(iter(hosts))
        if target.startswith(("http://", "https://")):
            base, pair, fp = parse_link(target)
            if not pair:
                raise ConnectError("В ссылке нет одноразового токена (#pair=…) — сделай новую "
                                   "/pair на хосте.", fatal=True)
            source = RemoteSource(store, base, fp, name=name, pair=pair)
        else:
            rec = hosts.get(target)
            if rec is None:
                raise ConnectError("Хоста «" + target + "» нет в списке: luna connect --list",
                                   fatal=True)
            source = RemoteSource(store, new_url or str(rec.get("url") or ""),
                                  str(rec.get("fp") or ""), name=target,
                                  device=str(rec.get("device") or ""))
        print("Подключаюсь к " + source.base + "…")
        host = source.connect()
    except ConnectError as exc:
        print("Не вышло: " + str(exc))
        return 1
    if new_url and source.name:
        store.put(source.name, url=new_url)
    print("На связи с " + host + ".")
    from ..ui.chat import run_chat

    return run_chat(connect=source, fake=True)
