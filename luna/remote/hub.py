"""Узел пульта: лента для телефона и почтовый ящик его действий.

Чат кладёт сюда то же, что видит сам: события агента и свои команды.
Телефон забирает их длинным опросом (GET с ожиданием до ~25 с), а не SSE:
быстрые туннели Cloudflare SSE не пропускают, а опрос идёт через любой
прокси. Эпоха меняется при смене сессии — телефон перечитывает ленту.
Действия телефона кладутся в ящик из потоков сервера, а выполняет их
главный цикл чата — тем же путём, что ввод с клавиатуры.
"""

from __future__ import annotations

import collections
import queue
import secrets
import threading

MAX_ITEMS = 20000
MAX_CHARS = 4_000_000
# Длинные строки внутри событий (вывод тулов) телефону — с обрезкой.
MAX_FIELD = 20000
_STREAMS = ("agent.text", "agent.thinking", "tool.output")


class Hub:
    def __init__(self):
        self._cond = threading.Condition()
        self._items: collections.deque = collections.deque()
        self._chars = 0
        self._seq = 0
        self.epoch = secrets.token_hex(4)
        self._state: dict = {}
        self._pstate: dict = {}  # состояние только для другой Луны (открытая выбиралка хоста)
        self._inbox: queue.Queue = queue.Queue()

    # --- со стороны чата (главный поток) -----------------------------------

    def publish(self, kind: str, data: dict, origin: str = "") -> None:
        if not isinstance(data, dict):
            return
        item = {"kind": kind, "data": _slim(data)}
        if origin:
            item["origin"] = origin  # кто прислал команду: его эхо ему не нужно
        size = _size(item)
        with self._cond:
            self._seq += 1
            self._items.append((self._seq, item, size))
            self._chars += size
            while self._items and (len(self._items) > MAX_ITEMS or self._chars > MAX_CHARS):
                self._chars -= self._items.popleft()[2]
            self._cond.notify_all()

    def reset(self, records: list | None = None) -> None:
        """Новая сессия или переключение: телефон начнёт ленту заново."""
        with self._cond:
            self._items.clear()
            self._chars = 0
            self.epoch = secrets.token_hex(4)
            self._cond.notify_all()
        for rec in records or ():
            if not isinstance(rec, dict):
                continue
            kind = rec.get("kind")
            if kind in ("event", "command"):
                self.publish(kind, rec.get("data") or {})

    def set_state(self, private: bool = False, **state) -> None:
        """private — состояние увидят только Луны по шифрованному каналу, не браузер."""
        with self._cond:
            target = self._pstate if private else self._state
            if any(target.get(k) != v for k, v in state.items()):
                target.update(state)
                self._seq += 1  # сдвиг номера будит ждущих и отдаёт свежее состояние
                self._cond.notify_all()

    def drain(self) -> list:
        out = []
        while True:
            try:
                out.append(self._inbox.get_nowait())
            except queue.Empty:
                return out

    # --- со стороны сервера (потоки запросов) --------------------------------

    def push(self, action: dict) -> None:
        self._inbox.put(action)

    def since(self, epoch: str, after: int, wait: float = 0.0, private: bool = False) -> dict:
        with self._cond:
            if epoch == self.epoch and after >= self._seq and wait > 0:
                self._cond.wait_for(lambda: epoch != self.epoch or self._seq > after,
                                    timeout=wait)
            reset = epoch != self.epoch or (self._items and after < self._items[0][0] - 1)
            start = 0 if reset else after
            items = [(seq, item) for seq, item, _ in self._items if seq > start]
            return {"epoch": self.epoch, "seq": self._seq, "reset": bool(reset),
                    "items": _merge(items),
                    "state": {**self._state, **(self._pstate if private else {})}}


def _slim(data: dict) -> dict:
    out = {}
    for key, value in data.items():
        if isinstance(value, str) and len(value) > MAX_FIELD:
            value = value[:MAX_FIELD] + "\n… (ещё " + str(len(value) - MAX_FIELD) + " симв.)"
        out[key] = value
    return out


def _size(item: dict) -> int:
    data = item["data"]
    return 64 + sum(len(v) for v in data.values() if isinstance(v, str))


def _merge(items: list) -> list:
    """Склеить подряд идущие куски стрима одного потока — меньше JSON телефону."""
    out: list = []
    for _seq, item in items:
        data = item["data"]
        kind = data.get("type") if item["kind"] == "event" else None
        if out and kind in _STREAMS:
            prev = out[-1]["data"]
            if (out[-1]["kind"] == "event" and prev.get("type") == kind
                    and prev.get("agent_id") == data.get("agent_id")
                    and prev.get("id") == data.get("id")):
                field = "text"
                merged = dict(prev)
                merged[field] = str(prev.get(field, "")) + str(data.get(field, ""))
                out[-1] = {"kind": "event", "data": merged}
                continue
        out.append(item)
    return out
