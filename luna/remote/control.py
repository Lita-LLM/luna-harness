"""Пульт с телефона: сервер, устройства, туннель — одним объектом для чата.

Чат зовёт pair()/stop()/install() по командам человека, отдаёт сюда
события и команды (publish), а в каждом poll забирает drain(): действия
телефона и сообщения для ленты из фоновых потоков (туннель, установка).
"""

from __future__ import annotations

import queue
import socket
import threading
from pathlib import Path

from . import tunnel as _tunnel
from .devices import Devices
from .hub import Hub
from .server import RemoteServer


class RemoteControl:
    def __init__(self, settings, root: Path):
        self.settings = settings
        self.root = Path(root)
        self.state_dir = self.root / "remote"
        self.bin_dir = self.root / "bin"
        self.hub = Hub()
        self.devices = Devices(self.state_dir / "devices.json")
        self.server = RemoteServer(self.hub, self.devices,
                                   port=int(settings.get("remote.port") or 0))
        self.tunnel: _tunnel.Tunnel | None = None
        self._notes: queue.Queue = queue.Queue()
        self._wanted_qr = False  # показать QR, как только туннель даст адрес
        self.installing = ""

    # --- для чата ---------------------------------------------------------------

    @property
    def active(self) -> bool:
        return self.server.running

    def publish(self, kind: str, data: dict) -> None:
        if self.server.running:
            self.hub.publish(kind, data)

    def drain(self) -> list:
        """[(kind, payload)]: ("action", dict) | ("notice", str) | ("qr", url)."""
        out = [("action", a) for a in self.hub.drain()]
        while True:
            try:
                out.append(self._notes.get_nowait())
            except queue.Empty:
                return out

    def pair(self, *, lan: bool = False) -> list:
        """Поднять пульт и выдать ссылку сопряжения; что сказать в ленту."""
        # Раз открытая локальная сеть остаётся открытой до /remote off:
        # иначе /pair для туннеля отрезал бы телефон в той же сети.
        want_lan = lan or (self.server.running and self.server.lan)
        if not self.server.running:
            self.server.lan = want_lan
            self.server.start()
        elif want_lan != self.server.lan:
            self.server.restart(lan=want_lan)
        out = []
        if lan:
            host = _lan_ip()
            out.append(("qr", "http://" + host + ":" + str(self.server.port)))
            out.append(("notice", "Пульт открыт в локальной сети, без шифрования — "
                                  "для домашней сети или Tailscale. Ссылка работает один "
                                  "раз и 5 минут."))
            return out
        if self.tunnel is not None and self.tunnel.url:
            out.append(("qr", self.tunnel.url))
            return out
        if self.tunnel is not None:
            self._wanted_qr = True
            out.append(("notice", "Туннель ещё поднимается — QR появится сам."))
            return out
        setting = str(self.settings.get("remote.tunnel") or "auto")
        if setting == "none":
            out.append(("notice", "Туннель выключен (remote.tunnel = none) — /pair lan "
                                  "даст ссылку для локальной сети."))
            return out
        name, exe = _tunnel.pick(setting, self.bin_dir)
        if exe is None:
            out.append(("missing", name))
            return out
        self._start_tunnel(name, exe)
        out.append(("notice", "Поднимаю туннель — " + _tunnel.NOTES[name] + ". QR появится сам."))
        return out

    def link(self, base: str) -> str:
        return base.rstrip("/") + "/#pair=" + self.devices.new_pair_token()

    def install(self, name: str, then_pair: bool = True) -> None:
        if self.installing:
            self._notes.put(("notice", "Уже ставлю " + self.installing + "…"))
            return
        self.installing = name

        def job() -> None:
            try:
                exe = _tunnel.install(name, self.bin_dir,
                                      say=lambda t: self._notes.put(("notice", t)))
                self._notes.put(("notice", name + " установлен: " + exe))
                if then_pair:
                    self._start_tunnel(name, exe)
                    self._notes.put(("notice", "Поднимаю туннель — " + _tunnel.NOTES[name]
                                     + ". QR появится сам."))
            except Exception as exc:  # noqa: BLE001 — установка не роняет чат
                self._notes.put(("error", "Не вышло поставить " + name + ": " + str(exc)[:300]))
            finally:
                self.installing = ""

        threading.Thread(target=job, name="luna-tunnel-install", daemon=True).start()

    def status(self) -> list:
        lines = []
        if not self.server.running:
            return ["Пульт выключен. /pair — включить и сопрячь телефон."]
        lines.append("Пульт включён: порт " + str(self.server.port)
                     + (", локальная сеть открыта" if self.server.lan else ", только туннель"))
        if self.tunnel is not None:
            lines.append("Туннель " + self.tunnel.name + ": " + (self.tunnel.url or "поднимается…"))
        devs = self.devices.list()
        if not devs:
            lines.append("Сопряжённых устройств нет.")
        for i, dev in enumerate(devs, 1):
            lines.append(str(i) + ". " + dev["name"] + " · id " + dev["id"])
        lines.append("/remote revoke <номер|all> — отозвать, /remote off — выключить.")
        return lines

    def stop(self) -> None:
        if self.tunnel is not None:
            tun, self.tunnel = self.tunnel, None
            threading.Thread(target=tun.stop, daemon=True).start()
        self.server.stop()
        self.server.lan = False

    # --- внутреннее -------------------------------------------------------------

    def _start_tunnel(self, name: str, exe: str) -> None:
        self._wanted_qr = True

        def on_url(url: str) -> None:
            if self._wanted_qr:
                self._wanted_qr = False
                self._notes.put(("qr", url))

        def on_fail(text: str) -> None:
            self._notes.put(("error", "Туннель " + name + ": " + text))
            if self.tunnel is tun:
                self.tunnel = None

        tun = _tunnel.Tunnel(name, exe, self.server.port, self.state_dir, on_url, on_fail)
        self.tunnel = tun
        tun.start()


def _lan_ip() -> str:
    # UDP connect пакетов не шлёт — лишь выбирает интерфейс с маршрутом наружу.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
