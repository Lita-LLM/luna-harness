"""Картинка из системного буфера обмена — по явной клавише (Alt+V), не опросом.

Терминал вставляет только текст, поэтому картинку берём у ОС напрямую:
Windows — WinAPI через ctypes (формат PNG, иначе DIB → PNG своими руками),
macOS — pngpaste или osascript, Linux — wl-paste или xclip. Скопированные в
проводнике файлы тоже годятся: вернём их пути.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from ..core import images


def grab():
    """("image", PNG/JPEG-байты) | ("files", [пути]) | None — пусто или недоступно."""
    try:
        if sys.platform == "win32":
            return _grab_windows()
        if sys.platform == "darwin":
            return _grab_mac()
        return _grab_linux()
    except images.ImageError:
        raise
    except Exception:  # noqa: BLE001 — чужой буфер не должен ронять Луну
        return None


# --- Windows ---

def _grab_windows():
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    shell32.DragQueryFileW.restype = wintypes.UINT

    def global_bytes(fmt: int) -> bytes:
        handle = user32.GetClipboardData(fmt)
        if not handle:
            return b""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return b""
        try:
            return ctypes.string_at(ptr, kernel32.GlobalSize(handle))
        finally:
            kernel32.GlobalUnlock(handle)

    # Буфер бывает занят другой программой долю секунды — пару раз повторим.
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return None
    try:
        png = user32.RegisterClipboardFormatW("PNG")
        if png and user32.IsClipboardFormatAvailable(png):
            data = global_bytes(png)
            if images.sniff(data[:16]) == "image/png":
                return "image", data
        for fmt in (17, 8):  # CF_DIBV5, CF_DIB
            if user32.IsClipboardFormatAvailable(fmt):
                data = global_bytes(fmt)
                if data:
                    return "image", images.dib_to_png(data)
        if user32.IsClipboardFormatAvailable(15):  # CF_HDROP — файлы из проводника
            handle = user32.GetClipboardData(15)
            count = shell32.DragQueryFileW(handle, 0xFFFFFFFF, None, 0)
            paths = []
            for i in range(count):
                size = shell32.DragQueryFileW(handle, i, None, 0)
                buf = ctypes.create_unicode_buffer(size + 1)
                shell32.DragQueryFileW(handle, i, buf, size + 1)
                paths.append(buf.value)
            return ("files", paths) if paths else None
    finally:
        user32.CloseClipboard()
    return None


# --- macOS ---

_MAC_SCRIPT = (
    'set p to POSIX file (system attribute "LUNA_CLIP_OUT")\n'
    "try\n"
    "  set d to the clipboard as «class PNGf»\n"
    "on error\n"
    '  return "none"\n'
    "end try\n"
    "set f to open for access p with write permission\n"
    "set eof f to 0\n"
    "write d to f\n"
    "close access f\n"
    'return "ok"\n')


def _grab_mac():
    if shutil.which("pngpaste"):
        done = subprocess.run(["pngpaste", "-"], capture_output=True, timeout=5)
        if done.returncode == 0 and images.sniff(done.stdout[:16]):
            return "image", done.stdout
    with tempfile.TemporaryDirectory(prefix="luna-clip-") as tmp:
        out = Path(tmp) / "clip.png"
        import os

        env = dict(os.environ, LUNA_CLIP_OUT=str(out))
        done = subprocess.run(["osascript", "-e", _MAC_SCRIPT], capture_output=True,
                              timeout=5, env=env)
        if done.returncode == 0 and out.is_file() and out.stat().st_size:
            return "image", out.read_bytes()
    return None


# --- Linux ---

def _run(cmd: list) -> bytes:
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return b""
    return done.stdout if done.returncode == 0 else b""


def _grab_linux():
    if shutil.which("wl-paste"):
        types = _run(["wl-paste", "--list-types"]).decode("utf-8", "replace").split()
        lister = lambda kind: _run(["wl-paste", "--no-newline", "--type", kind])  # noqa: E731
    elif shutil.which("xclip"):
        types = _run(["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"]
                     ).decode("utf-8", "replace").split()
        lister = lambda kind: _run(["xclip", "-selection", "clipboard", "-t", kind, "-o"])  # noqa: E731
    else:
        return None
    for kind in ("image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp"):
        if kind in types:
            data = lister(kind)
            if images.sniff(data[:16]):
                return "image", data
    if "text/uri-list" in types:
        paths = [unquote(urlparse(line.strip()).path)
                 for line in lister("text/uri-list").decode("utf-8", "replace").splitlines()
                 if line.strip().startswith("file://")]
        if paths:
            return "files", paths
    return None
