"""Вывод команд Windows в чужих кодировках: dir и PowerShell пишут в OEM (cp866),
Python и старые программы — в ANSI (cp1251), git и node — в UTF-8. В одном выводе
бывает всё сразу, поэтому решаем построчно."""

from __future__ import annotations

import re
import sys

IS_WINDOWS = sys.platform == "win32"

# Частоты букв русского языка, %: в своей кодировке строка набирает их больше.
_FREQ = dict(zip("оеаинтсрвлкмдпуяыьгзбчйхжшюцщэфёъ",
                 (11, 8.5, 8, 7.4, 6.7, 6.3, 5.5, 4.7, 4.5, 4.4, 3.5, 3.2, 3, 2.8, 2.6, 2, 1.9,
                  1.7, 1.7, 1.6, 1.6, 1.4, 1.2, 1, 0.9, 0.7, 0.6, 0.5, 0.4, 0.3, 0.3, 0.1, 0.1)))
_CAPITAL = 0.3  # заглавные весят меньше: их полно и в кракозябрах
_MARGIN = 1.2   # спорное — за OEM: в ней пишут сами команды Windows
_SHORT = 3      # по стольким буквам не судят: берём решение по всему выводу
_BOX = ("───", "═══")  # рамки tree: в cp1251 это были бы «ДДД» и «ННН»
# Разделитель разрядов у dir: в cp1251 тот же байт читается буквой «я».
_GROUPS = re.compile(rb"(?<=\d)[\xa0\xff](?=\d{3})")


def system_pages():
    """(OEM, ANSI) этой Windows или None."""
    if not IS_WINDOWS:
        return None
    try:
        import ctypes

        kernel = ctypes.windll.kernel32
        return "cp" + str(kernel.GetOEMCP()), "cp" + str(kernel.GetACP())
    except Exception:  # noqa: BLE001 — нет ctypes/kernel32
        return None


def _score(text: str) -> float:
    return sum(_FREQ.get(char, 0) or _FREQ.get(char.lower(), 0) * _CAPITAL for char in text)


def _prefer(data: bytes, oem: str, ansi: str) -> str:
    """Какой из двух кодировок читать эти байты."""
    data = _GROUPS.sub(b" ", data)
    first = data.decode(oem, errors="replace")
    if any(box in first for box in _BOX):
        return oem
    second = data.decode(ansi, errors="replace")
    return ansi if _score(second) > _score(first) * _MARGIN else oem


def decode_output(raw: bytes, pages=None) -> str:
    """Байты вывода → текст; не падает. pages — (OEM, ANSI), по умолчанию системные."""
    if not raw:
        return ""
    raw = raw.replace(b"\r\n", b"\n")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    pages = pages or system_pages()
    if pages is None:
        return raw.decode("utf-8", errors="replace")
    lines, foreign = [], {}
    for number, line in enumerate(raw.split(b"\n")):
        try:
            lines.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            lines.append("")
            foreign[number] = line
    try:
        overall = _prefer(b"\n".join(foreign.values()), *pages)
        for number, line in foreign.items():
            short = sum(byte > 127 for byte in line) <= _SHORT
            lines[number] = line.decode(overall if short else _prefer(line, *pages),
                                        errors="replace")
    except LookupError:  # системная страница, которой Python не знает
        return raw.decode("utf-8", errors="replace")
    return "\n".join(lines)
