"""Окно модели: сколько токенов контекста она принимает.

Раньше это была только настройка (128000 всем), и у модели на 200к «прилив»
срабатывал на половине окна. Теперь по порядку: ручная настройка → настоящий
потолок из отказа сервера → список моделей провайдера → 128000.

Список провайдера — слово на веру: цифра бывает занижена или завышена.
Поэтому, пока сервер ни разу не отказал, Луна не сжимает заранее, а даёт
разговору перерасти цифру и смотрит: приняли — цифра была мала, отказали —
узнали настоящее окно, сжали и повторили.
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

from ..core.fsutil import atomic_write_text

DEFAULT_WINDOW = 128_000
# Ступени «следующего окна», когда модель приняла больше заявленного.
SIZES = (16_000, 32_000, 64_000, 128_000, 200_000, 256_000, 400_000, 512_000,
         1_000_000, 2_000_000)
LIST_TTL = 24 * 3600          # список моделей перечитываем раз в сутки
LIMIT_TTL = 30 * 24 * 3600    # выученный потолок забываем: сервер могли обновить
# Поля списка моделей у разных провайдеров; первыми — предел именно входа.
LIST_FIELDS = ("max_input_tokens", "inputTokenLimit", "context_length",
               "context_window", "max_context_length", "max_model_len")

_LIMIT_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"maximum context length (?:is|of) (\d[\d,]*)",
    r">\s*(\d[\d,]*)\s*maximum",                       # Anthropic: N tokens > M maximum
    r"\+\s*\d+\s*>\s*(\d[\d,]*)",                      # Anthropic: вход + max_tokens > M
    r"maximum number of tokens allowed \(?(\d[\d,]*)",  # Gemini
    r"context (?:size|window) \(?(?:of |is )?(\d[\d,]*)",  # llama.cpp и похожие
    r"\"n_ctx\"\s*:\s*(\d+)",
))

_FILE_LOCK = threading.Lock()


def parse_limit(body: str) -> int:
    """Настоящее окно из текста отказа; 0 — сервер его не назвал."""
    for pattern in _LIMIT_PATTERNS:
        found = pattern.search(body or "")
        if found:
            value = int(found.group(1).replace(",", ""))
            if 1_000 <= value <= 20_000_000:
                return value
    return 0


def listed_window(items, model: str) -> int:
    """Окно модели из ответа /models; 0 — провайдер не сказал."""
    want = model.lower()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        names = [str(item.get(key) or "") for key in ("id", "name")]
        names = [n[len("models/"):] if n.startswith("models/") else n for n in names]
        if want not in [n.lower() for n in names]:
            continue
        for source in (item, item.get("top_provider")):
            if not isinstance(source, dict):
                continue
            for field in LIST_FIELDS:
                value = source.get(field)
                if isinstance(value, (int, float)) and value >= 1_000:
                    return int(value)
    return 0


def next_size(tokens: int) -> int:
    for size in SIZES:
        if size > tokens:
            return size
    return tokens * 2


class WindowBook:
    """Окна по моделям; выученное лежит в windows.json каталога данных."""

    def __init__(self, settings=None, clock=time.time):
        self.settings = settings
        self._clock = clock
        home = getattr(settings, "home_dir", None)
        self.path = Path(home) / "windows.json" if home else None
        self._memory: dict = {}
        self._last: dict = {}    # ключ → (символов истории, входных токенов)
        self._muted: set = set()  # тут отказа не дождаться: не перерастаем

    # --- память -------------------------------------------------------------

    def _on_disk(self) -> bool:
        # Новолуние следов не оставляет: настройки там только в памяти.
        return self.path is not None and not getattr(self.settings, "ephemeral", False)

    def _all(self) -> dict:
        if not self._on_disk():
            return self._memory
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def entry(self, key: str) -> dict:
        item = self._all().get(key)
        return item if isinstance(item, dict) else {}

    def _update(self, key: str, **fields) -> None:
        with _FILE_LOCK:
            data = dict(self._all())
            data[key] = dict(data.get(key) or {}, **fields)
            if not self._on_disk():
                self._memory = data
                return
            try:
                atomic_write_text(self.path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")
            except OSError:
                self._memory = data

    # --- что считать окном ---------------------------------------------------

    def manual(self) -> int:
        if self.settings is None:
            return 0
        try:
            return max(0, int(self.settings.get("model.context_tokens", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def limit(self, key: str) -> int:
        """Потолок, выученный из отказа сервера; 0 — отказов не было."""
        item = self.entry(key)
        value = int(item.get("limit") or 0)
        if value and self._clock() - float(item.get("limit_at") or 0) < LIMIT_TTL:
            return value
        return 0

    def window(self, key: str) -> int:
        manual, limit = self.manual(), self.limit(key)
        if manual:
            return min(manual, limit) if limit else manual
        if limit:
            return limit
        item = self.entry(key)
        base = int(item.get("listed") or 0) or DEFAULT_WINDOW
        seen = int(item.get("seen") or 0)
        return next_size(seen) if seen > base else base

    def needs_list(self, key: str) -> bool:
        if not key or self.manual():
            return False
        return self._clock() - float(self.entry(key).get("listed_at") or 0) >= LIST_TTL

    def set_listed(self, key: str, tokens: int) -> None:
        self._update(key, listed=int(tokens), listed_at=self._clock())

    def mute(self, key: str) -> None:
        self._muted.add(key)

    def probing(self, key: str) -> bool:
        """Цифра не проверена отказом: даём разговору перерасти её."""
        if not key or key in self._muted or key not in self._last:
            return False
        if self.manual() or self.limit(key):
            return False
        return self.settings is None or bool(self.settings.get("model.context_probe", True))

    # --- что узнали из ответов ------------------------------------------------

    def accepted(self, key: str, tokens: int, chars: int) -> int:
        """Сервер принял запрос. Новое окно, если принял больше прежнего."""
        # Без usage (прерванный стрим, скупой провайдер) проверять нечего:
        # пробы не будет, пока не увидим хоть одну настоящую цифру.
        if not key or tokens <= 0:
            return 0
        prev = self._last.get(key)
        self._last[key] = (chars, tokens)
        # История заметно выросла, а вход — нет: сервер молча режет, отказа
        # от него не будет, и перерастать цифру нельзя.
        if prev and chars - prev[0] > 12_000 and tokens <= prev[1]:
            self.mute(key)
        before = self.window(key)
        item = self.entry(key)
        base = int(item.get("listed") or 0) or DEFAULT_WINDOW
        if tokens > base and tokens > int(item.get("seen") or 0):
            self._update(key, seen=tokens)
        after = self.window(key)
        return after if after > before else 0

    def refused(self, key: str, body: str, estimate: int) -> int:
        """Отказ по переполнению: запомнить настоящий потолок и вернуть его."""
        old = self.limit(key)
        value = parse_limit(body)
        if not value:
            base = self.window(key)
            seen = self._last.get(key, (0, 0))[1]
            # Последний принятый запрос — почти ровно потолок; если он мал
            # (влетела огромная вставка), берём долю от прежней цифры.
            value = seen if seen >= base // 2 else int(min(estimate or base, base) * 0.8)
        if old and value >= old:
            value = int(old * 0.8)  # уже учили, а всё равно не лезет
        value = max(1_000, value)
        self._update(key, limit=value, limit_at=self._clock(), seen=0)
        return value
