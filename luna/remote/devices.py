"""Сопряжение и устройства пульта.

Ссылка сопряжения — одноразовая и живёт 5 минут, как у opencode pair; она
меняется на токен устройства. На диске — только sha256 токенов: файл
устройств утёк — войти по нему нельзя. Устройства отзываются по одному
(у эталона — только все разом сменой пароля).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from pathlib import Path

PAIR_TTL = 300.0
DEVICE_TTL = 30 * 24 * 3600.0
# Неверных попыток сопряжения до блокировки: дальше — только новый /pair.
PAIR_FAILS = 20


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Devices:
    def __init__(self, path: Path | str | None, *, clock=time.time):
        self.path = Path(path) if path is not None else None
        self._clock = clock
        self._lock = threading.Lock()
        self._pair: dict = {}  # хеш одноразового токена → срок
        self._fails = 0
        self._devices: list = self._load()
        self._dirty_seen = 0.0

    # --- сопряжение -----------------------------------------------------------

    def new_pair_token(self) -> str:
        token = secrets.token_urlsafe(18)
        with self._lock:
            now = self._clock()
            self._pair = {h: t for h, t in self._pair.items() if t > now}
            self._pair[_hash(token)] = now + PAIR_TTL
            self._fails = 0
        return token

    def pair(self, token: str, name: str = "", kind: str = "web") -> str | None:
        """Одноразовый токен → токен устройства; None — нет, истёк или блок.

        kind: web — страница в браузере (права урезаны), luna — другая Луна
        по шифрованному каналу (полный доступ)."""
        with self._lock:
            now = self._clock()
            if self._fails >= PAIR_FAILS:
                return None
            until = self._pair.pop(_hash(str(token or "")), None)
            if until is None or until < now:
                self._fails += 1
                return None
            device = secrets.token_urlsafe(32)
            self._devices.append({
                "id": secrets.token_hex(4),
                "name": _clean_name(name),
                "kind": "luna" if kind == "luna" else "web",
                "hash": _hash(device),
                "created": now,
                "seen": now,
                "expires": now + DEVICE_TTL,
            })
            self._save()
        return device

    # --- устройства -------------------------------------------------------------

    def check(self, token: str) -> dict | None:
        if not token:
            return None
        digest = _hash(token)
        with self._lock:
            now = self._clock()
            for dev in self._devices:
                if secrets.compare_digest(dev["hash"], digest) and dev["expires"] > now:
                    dev.setdefault("kind", "web")
                    dev["seen"] = now
                    # Отметку «был» пишем не чаще раза в минуту: опрос частый.
                    if now - self._dirty_seen > 60:
                        self._dirty_seen = now
                        self._save()
                    return dict(dev)
        return None

    def list(self) -> list:
        with self._lock:
            now = self._clock()
            return [dict(d) for d in self._devices if d["expires"] > now]

    def revoke(self, which: str) -> int:
        """По id, по номеру из списка (с 1) или all; сколько отозвано."""
        with self._lock:
            now = self._clock()
            alive = [d for d in self._devices if d["expires"] > now]
            if which == "all":
                gone = len(alive)
                self._devices = []
            else:
                target = None
                if which.isdigit() and 1 <= int(which) <= len(alive):
                    target = alive[int(which) - 1]
                else:
                    target = next((d for d in alive if d["id"] == which), None)
                if target is None:
                    return 0
                self._devices = [d for d in alive if d is not target]
                gone = 1
            self._save()
        return gone

    # --- диск -------------------------------------------------------------------

    def _load(self) -> list:
        if self.path is None or not self.path.is_file():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            items = data.get("devices") if isinstance(data, dict) else None
            return [d for d in items or [] if isinstance(d, dict)
                    and isinstance(d.get("hash"), str) and "expires" in d]
        except (OSError, ValueError):
            return []

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"devices": self._devices}, ensure_ascii=False,
                                      indent=1), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except OSError:
            pass


def _clean_name(name: str) -> str:
    text = " ".join(str(name or "").split())
    return "".join(ch for ch in text if ch.isprintable())[:60] or "устройство"
