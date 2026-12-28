"""Панель «Контекст» (ЗАДАЧА-16): из чего состоит контекст сессии.

Данные — лента экрана (app.entries) и PanelData: доли по видам записей,
крупнейшие сообщения, кандидаты на сжатие. Токены — оценка: занятый объём
(процент × размер окна из события usage или настройки) делится между
видами пропорционально символам. Честная оценка, не замер провайдера.
"""

from __future__ import annotations

import heapq
import json

from . import PanelContent, register_panel
from .builtin import panel_data

_GROUPS = (
    ("agent", "ответы агента"),
    ("tool", "тулы и их вывод"),
    ("user", "сообщения человека"),
    ("thinking", "рассуждения"),
    ("other", "служебное"),
)


def _group_of(kind: str) -> str:
    if kind in ("agent", "tool", "user", "thinking"):
        return kind
    return "other"


def _entry_chars(entry) -> int:
    total = len(entry.text or "")
    if entry.kind == "tool":
        total += len(entry.output or "") + len(entry.summary or "")
        if entry.args:
            total += _args_chars(entry)
    return total


def _args_chars(entry) -> int:
    # Панель считается на каждом кадре: переводить в JSON аргументы всех
    # вызовов заново — заметный тормоз на длинном разговоре.
    cached = getattr(entry, "_args_chars", None)
    if cached is not None and cached[0] is entry.args:
        return cached[1]
    try:
        size = len(json.dumps(entry.args, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        size = len(str(entry.args))
    entry._args_chars = (entry.args, size)
    return size


def _bar(pct: float, width: int) -> str:
    cells = max(4, min(16, width // 3))
    filled = int(round(cells * max(0.0, min(100.0, pct)) / 100.0))
    return "█" * filled + "░" * (cells - filled)


def _first_line(entry) -> str:
    text = (entry.text or entry.summary or "").strip().split("\n")[0]
    if entry.kind == "tool":
        text = (entry.name + " " + (entry.summary or "")).strip()
    return text[:44]


class ContextPanel(PanelContent):
    """Состав контекста по долям + крупнейшие записи + кандидаты на сжатие."""

    def __init__(self):
        super().__init__("Контекст")

    def lines(self, app, width: int) -> list:
        data = panel_data(app)
        entries = list(getattr(app, "entries", []) or [])
        settings = getattr(app, "settings", None)
        window = data.context_window
        if not window and settings is not None:
            try:
                window = int(settings.get("model.context_tokens") or 0)
            except Exception:  # noqa: BLE001 — панель не роняет экран
                window = 0
        used = int(window * data.context_pct / 100) if window else 0
        head = "занято: " + str(data.context_pct) + "%"
        if window:
            head += " · ≈" + str(used) + " из " + str(window) + " токенов"
        out = [head, ""]
        if not entries:
            out.append("лента пуста — контекста пока нет")
            return out
        chars: dict = {}
        total = 0
        sizes = [_entry_chars(entry) for entry in entries]
        for entry, size in zip(entries, sizes):
            total += size
            group = _group_of(entry.kind)
            chars[group] = chars.get(group, 0) + size
        for group, title in _GROUPS:
            size = chars.get(group, 0)
            if not size:
                continue
            pct = 100.0 * size / total if total else 0.0
            out.append(title + ": " + format(pct, ".0f") + "%")
            out.append("  " + _bar(pct, width))
        out.append("")
        out.append("крупнейшие сообщения:")
        for i in heapq.nlargest(5, range(len(entries)), key=sizes.__getitem__):
            out.append("  " + str(sizes[i]) + " симв · " + _first_line(entries[i]))
        heavy = [i for i, e in enumerate(entries)
                 if e.kind == "tool" and len(e.output or "") > 2000]
        if heavy:
            heavy_chars = sum(sizes[i] for i in heavy)
            share = format(100.0 * heavy_chars / total, ".0f") if total else "0"
            out.append("")
            out.append("кандидаты на сжатие: вывод тулов — " + str(len(heavy))
                       + " записей, ≈" + share + "% ленты (/compact)")
        return out


register_panel("context", "Контекст", ContextPanel,
               aliases=("context", "контекст"))
