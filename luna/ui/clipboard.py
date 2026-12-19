"""Буфер обмена из полноэкранного режима (ЗАДАЧА-06, п. 4).

Основной путь — OSC 52: приложение пишет escape-последовательность,
а терминал сам кладёт текст в системный буфер — доступ к системе не
нужен, работает и по ssh. На Windows ещё и кладём текст в системный буфер
сами (CF_UNICODETEXT): старые ConPTY-хосты OSC 52 не понимают. clip.exe —
последний запасной путь. Что сработало — возвращает copy_text строкой
(«osc52», «clip», «osc52+clip» или «none»).
"""

from __future__ import annotations

import base64
import subprocess
import sys
import time

IS_WINDOWS = sys.platform == "win32"


def osc52_sequence(text: str) -> str:
    """OSC 52: задать буфер обмена терминала текстом (UTF-8, base64)."""
    payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return "\x1b]52;c;" + payload + "\a"


def _console_encoding() -> str:
    """Кодировка, в которой clip.exe прочтёт stdin: кодовая страница консоли (OEM)."""
    try:
        import ctypes

        cp = int(ctypes.windll.kernel32.GetConsoleCP() or 0)
    except (AttributeError, OSError, ValueError):
        cp = 0
    if cp == 65001:
        return "utf-8"
    if cp:
        return "cp" + str(cp)
    return "oem"


def _clip_exe(text: str) -> bool:
    """clip.exe читает stdin в кодовой странице консоли, а не в ANSI:
    cp1251 вместо cp866 давал «╧юяЁюсєщ» вместо «Попробуй»."""
    try:
        encoding = _console_encoding()
        try:
            data = text.encode(encoding, errors="replace")
        except LookupError:
            data = text.encode("utf-8", errors="replace")
        proc = subprocess.run(["clip.exe"], input=data,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=5, check=False)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _set_unicode_text(text: str) -> bool:
    """Текст прямо в буфер Windows как CF_UNICODETEXT — без угадывания кодировок."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, ImportError, OSError):
        return False
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    data = text.encode("utf-16-le") + b"\x00\x00"
    # Буфер мог держать другой процесс (менеджер буфера, тот же терминал) — ждём чуть-чуть.
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return False
    try:
        if not user32.EmptyClipboard():
            return False
        handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
        if not handle:
            return False
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            return False
        ctypes.memmove(pointer, data, len(data))
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
            kernel32.GlobalFree(handle)  # буфер не взял — память наша
            return False
        return True
    finally:
        user32.CloseClipboard()


def _windows_copy(text: str) -> bool:
    return _set_unicode_text(text) or _clip_exe(text)


def copy_text(text: str, write=None) -> str:
    """Скопировать текст всеми доступными путями; вернуть, что сработало.

    write — функция записи в терминал (для OSC 52); без неё — только буфер Windows.
    """
    ways = []
    if write is not None:
        write(osc52_sequence(text))
        ways.append("osc52")
    if IS_WINDOWS and _windows_copy(text):
        ways.append("clip")
    return "+".join(ways) if ways else "none"
