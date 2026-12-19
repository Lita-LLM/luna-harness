"""Картинки: распознать по байтам, ужать, сложить файлом, отдать частью сообщения.

Часть сообщения с картинкой — {"type": "image", "media_type", "data": base64,
"ref": путь к файлу, "name", "bytes", "width", "height"} (формат роутера,
router/types.py). В журнал, события и снимки истории base64 не попадает:
там только ref, а hydrate() подгружает байты обратно с диска. Хранилище —
по содержимому (sha256), одна и та же картинка лежит один раз.

Только стандартная библиотека: PNG собираем сами (zlib), ужимаем через
Pillow, если он есть, иначе средствами ОС (System.Drawing в Windows, sips
в macOS, ImageMagick в Linux). Нечем ужать — честный отказ с размером.
"""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

PNG_SIG = b"\x89PNG\r\n\x1a\n"
EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
       "image/bmp": ".bmp"}
SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
# Провайдеры режут картинку больше 5 МБ base64 (≈3,75 МБ байтов) и длиннее
# 8000 px по стороне; ужимаем заранее, чтобы ход не падал на чужом лимите.
HARD_EDGE = 8000
DEFAULT_EDGE = 2000
DEFAULT_MB = 3.75
# Сколько символов контекста «стоит» картинка в оценке заполнения:
# ~1500 токенов у основных провайдеров, base64 считать нельзя — он в разы больше.
CONTEXT_CHARS = 6000


class ImageError(ValueError):
    """Картинку не приложить; текст — для человека."""


# --- распознать ---

def sniff(data: bytes) -> str | None:
    """MIME по первым байтам; None — не картинка (или формат не поддержан)."""
    if data.startswith(PNG_SIG):
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM" and len(data) > 54:
        return "image/bmp"
    return None


def looks_like_image_path(path) -> bool:
    return str(path).lower().endswith(SUFFIXES)


def dimensions(data: bytes, media_type: str) -> tuple[int, int] | None:
    """(ширина, высота) из заголовка; None — не разобрали (это не ошибка)."""
    try:
        if media_type == "image/png" and len(data) >= 24:
            return struct.unpack(">II", data[16:24])
        if media_type == "image/gif" and len(data) >= 10:
            return struct.unpack("<HH", data[6:10])
        if media_type == "image/jpeg":
            return _jpeg_size(data)
        if media_type == "image/webp":
            return _webp_size(data)
    except struct.error:
        return None
    return None


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    i = 2
    n = len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
            i += 1 if marker == 0xFF else 2
            continue
        length = struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = struct.unpack(">HH", data[i + 5:i + 9])
            return width, height
        i += 2 + length
    return None


def _webp_size(data: bytes) -> tuple[int, int] | None:
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        w = int.from_bytes(data[24:27], "little") + 1
        h = int.from_bytes(data[27:30], "little") + 1
        return w, h
    if chunk == b"VP8 " and len(data) >= 30:
        w, h = struct.unpack("<HH", data[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if chunk == b"VP8L" and len(data) >= 25:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return None


# --- PNG своими руками (буфер Windows отдаёт DIB, BMP провайдеры не берут) ---

def encode_png(width: int, height: int, pixels: bytes, channels: int) -> bytes:
    """Сырые строки сверху вниз (RGB или RGBA, 8 бит) → PNG."""
    color = {3: 2, 4: 6}[channels]
    stride = width * channels
    raw = bytearray()
    view = memoryview(pixels)
    for y in range(height):
        raw.append(0)
        raw += view[y * stride:(y + 1) * stride]

    def chunk(tag: bytes, body: bytes) -> bytes:
        return (struct.pack(">I", len(body)) + tag + body
                + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, color, 0, 0, 0)
    return (PNG_SIG + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))


def _mask_byte(mask: int) -> int | None:
    """Номер байта для 8-битной маски канала (0x00FF0000 → 2)."""
    for idx in range(4):
        if mask == 0xFF << (8 * idx):
            return idx
    return None


def dib_to_png(dib: bytes, pixel_offset: int | None = None) -> bytes:
    """DIB из буфера обмена Windows (CF_DIB/CF_DIBV5) или тело BMP → PNG.

    Поддержаны 24 и 32 бита без сжатия и с масками каналов — так отдают
    картинку все обычные программы; палитры и RLE — честный отказ.
    """
    if len(dib) < 40:
        raise ImageError("Картинка в буфере повреждена")
    (size, width, height, _planes, bpp, compression, _img_size,
     _xppm, _yppm, colors, _important) = struct.unpack("<IiiHHIIiiII", dib[:40])
    if width <= 0 or height == 0 or bpp not in (24, 32) or compression not in (0, 3, 6):
        raise ImageError("Формат картинки в буфере не поддержан (" + str(bpp) + " бит, сжатие "
                         + str(compression) + "); сохраните её файлом и вложите путь")
    masks = (0x00FF0000, 0x0000FF00, 0x000000FF, 0)
    extra = 0
    if compression in (3, 6):
        if size >= 56:
            masks = struct.unpack("<IIII", dib[40:56])
        elif size == 40:
            count = 4 if compression == 6 else 3
            got = struct.unpack("<" + "I" * count, dib[40:40 + 4 * count])
            masks = tuple(got) + (0,) * (4 - count)
            extra = 4 * count
    if pixel_offset is None:
        pixel_offset = size + extra + colors * 4
    top_down = height < 0
    height = abs(height)
    step = bpp // 8
    stride = ((width * bpp + 31) // 32) * 4
    data = dib[pixel_offset:pixel_offset + stride * height]
    if len(data) < stride * height:
        raise ImageError("Картинка в буфере обрезана")
    if bpp == 24:
        order = (2, 1, 0, None)
    else:
        order = tuple(_mask_byte(m) if m else None for m in masks)
        if None in order[:3]:
            raise ImageError("Маски цветов картинки в буфере не поддержаны")
    use_alpha = bpp == 32 and order[3] is not None
    if use_alpha:
        alpha = data[order[3]::4]
        # Альфа «вся 0» — значит её просто не заполнили (частый случай у
        # скриншотов): такая картинка непрозрачна, а не пуста.
        if alpha.count(0) == len(alpha) or alpha.count(255) == len(alpha):
            use_alpha = False
    channels = 4 if use_alpha else 3
    out = bytearray(width * height * channels)
    row_out = width * channels
    rows = range(height) if top_down else range(height - 1, -1, -1)
    line = bytearray(row_out)
    for y_out, y_in in enumerate(rows):
        row = data[y_in * stride:y_in * stride + width * step]
        for ch in range(channels):
            line[ch::channels] = row[order[ch]::step]
        out[y_out * row_out:(y_out + 1) * row_out] = line
    return encode_png(width, height, bytes(out), channels)


def bmp_to_png(data: bytes) -> bytes:
    offset = struct.unpack("<I", data[10:14])[0]
    return dib_to_png(data[14:], pixel_offset=offset - 14)


# --- ужать ---

def limits(settings=None) -> tuple[int, int]:
    """(длинная сторона, байт) из настроек vision.*."""
    edge, mb = DEFAULT_EDGE, DEFAULT_MB
    if settings is not None:
        try:
            edge = int(settings.get("vision.max_edge", DEFAULT_EDGE) or DEFAULT_EDGE)
            mb = float(settings.get("vision.max_mb", DEFAULT_MB) or DEFAULT_MB)
        except (TypeError, ValueError):
            pass
    edge = max(256, min(HARD_EDGE, edge))
    return edge, int(max(0.1, min(DEFAULT_MB, mb)) * 1024 * 1024)


def _resize_pillow(src: Path, dst: Path, edge: int, fmt: str) -> bool:
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return False
    with Image.open(src) as im:
        im.thumbnail((edge, edge))
        if fmt == "JPEG" and im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        im.save(dst, fmt, quality=85)
    return True


# Пути — через переменные окружения: так кириллица в пути не ломается о
# кодировку командной строки PowerShell.
_PS_RESIZE = (
    "Add-Type -AssemblyName System.Drawing;"
    "$i=[System.Drawing.Image]::FromFile($env:LUNA_IMG_IN);"
    "$e=[double]$env:LUNA_IMG_EDGE;$s=[Math]::Min(1.0,$e/[Math]::Max($i.Width,$i.Height));"
    "$w=[int][Math]::Max(1,$i.Width*$s);$h=[int][Math]::Max(1,$i.Height*$s);"
    "$b=New-Object System.Drawing.Bitmap($w,$h);$g=[System.Drawing.Graphics]::FromImage($b);"
    "$g.InterpolationMode='HighQualityBicubic';$g.DrawImage($i,0,0,$w,$h);"
    "if($env:LUNA_IMG_FMT -eq 'JPEG'){$f=[System.Drawing.Imaging.ImageFormat]::Jpeg}"
    "else{$f=[System.Drawing.Imaging.ImageFormat]::Png};"
    "$b.Save($env:LUNA_IMG_OUT,$f);$g.Dispose();$b.Dispose();$i.Dispose()"
)


def _resize_os(src: Path, dst: Path, edge: int, fmt: str) -> bool:
    env = dict(os.environ)
    if sys.platform == "win32":
        exe = shutil.which("powershell") or shutil.which("pwsh")
        if not exe:
            return False
        env.update(LUNA_IMG_IN=str(src), LUNA_IMG_OUT=str(dst),
                   LUNA_IMG_EDGE=str(edge), LUNA_IMG_FMT=fmt)
        cmd = [exe, "-NoProfile", "-NonInteractive", "-Command", _PS_RESIZE]
    elif sys.platform == "darwin" and shutil.which("sips"):
        cmd = ["sips", "-Z", str(edge), "-s", "format", "jpeg" if fmt == "JPEG" else "png",
               str(src), "--out", str(dst)]
    else:
        tool = shutil.which("magick") or shutil.which("convert")
        if not tool:
            return False
        cmd = [tool, str(src), "-resize", str(edge) + "x" + str(edge) + ">", str(dst)]
    try:
        done = subprocess.run(cmd, env=env, capture_output=True, timeout=60,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and dst.is_file() and dst.stat().st_size > 0


def shrink(data: bytes, media_type: str, edge: int, max_bytes: int):
    """Ужать до стороны edge и max_bytes байт: (данные, MIME) или None."""
    with tempfile.TemporaryDirectory(prefix="luna-img-") as tmp:
        src = Path(tmp) / ("in" + EXT.get(media_type, ".png"))
        src.write_bytes(data)
        # Сперва тот же формат (PNG сохраняет текст скриншотов чётким),
        # потом JPEG и меньше сторона — пока не влезет в лимит.
        plan = [(edge, "PNG" if media_type == "image/png" else "JPEG"),
                (edge, "JPEG"), (int(edge * 0.75), "JPEG"), (edge // 2, "JPEG")]
        for side, fmt in plan:
            dst = Path(tmp) / ("out-" + str(side) + (".jpg" if fmt == "JPEG" else ".png"))
            ok = False
            for resize in (_resize_pillow, _resize_os):
                try:
                    ok = resize(src, dst, side, fmt)
                except Exception:  # noqa: BLE001 — чужая библиотека/ОС: пробуем следующий способ
                    ok = False
                if ok:
                    break
            if not ok:
                return None
            out = dst.read_bytes()
            if len(out) <= max_bytes:
                return out, ("image/jpeg" if fmt == "JPEG" else "image/png")
    return None


# --- хранилище ---

def store_dir() -> Path:
    from . import newmoon
    from .paths import luna_home

    return newmoon.redirect(luna_home() / "local" / "images", "images")


def save(data: bytes, media_type: str, folder: Path | None = None) -> Path:
    from .fsutil import atomic_write

    folder = folder or store_dir()
    path = folder / (hashlib.sha256(data).hexdigest()[:32] + EXT.get(media_type, ".png"))
    if not path.is_file():
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write(path, data, durable=False)
    return path


def prepare(data: bytes, name: str = "", *, settings=None, folder: Path | None = None) -> dict:
    """Байты картинки → часть сообщения (уже ужатая и сохранённая файлом)."""
    media_type = sniff(data)
    if media_type is None:
        raise ImageError("Это не картинка (поддержаны PNG, JPEG, GIF, WebP, BMP)")
    if media_type == "image/bmp":
        data, media_type = bmp_to_png(data), "image/png"
    edge, max_bytes = limits(settings)
    size = dimensions(data, media_type)
    too_long = bool(size) and max(size) > edge
    if len(data) > max_bytes or too_long:
        smaller = shrink(data, media_type, edge, max_bytes)
        if smaller is not None:
            data, media_type = smaller
            size = dimensions(data, media_type)
        elif len(data) > max_bytes or (size and max(size) > HARD_EDGE):
            raise ImageError(
                "Картинка слишком большая (" + human_size(len(data))
                + (", " + str(size[0]) + "×" + str(size[1]) if size else "")
                + "), а ужать её нечем: поставьте Pillow (pip install pillow)"
                + (" или ImageMagick" if sys.platform not in ("win32", "darwin") else ""))
    path = save(data, media_type, folder)
    part = {"type": "image", "media_type": media_type,
            "data": base64.b64encode(data).decode("ascii"), "ref": str(path),
            "name": name or path.name, "bytes": len(data)}
    if size:
        part["width"], part["height"] = int(size[0]), int(size[1])
    return part


def from_path(path, *, settings=None, folder: Path | None = None) -> dict:
    p = Path(path).expanduser()
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise ImageError("Не открыть " + str(p) + ": " + (exc.strerror or str(exc))) from exc
    return prepare(data, p.name, settings=settings, folder=folder)


def from_b64(data: str, media_type: str = "", name: str = "", *, settings=None,
             folder: Path | None = None) -> dict:
    try:
        raw = base64.b64decode(data, validate=False)
    except (ValueError, TypeError) as exc:
        raise ImageError("Картинка пришла битой (base64)") from exc
    return prepare(raw, name, settings=settings, folder=folder)


# --- журнал и история: base64 только в памяти ---

META_KEYS = ("type", "media_type", "ref", "name", "bytes", "width", "height")


def is_image(part) -> bool:
    return isinstance(part, dict) and part.get("type") == "image"


def strip(part: dict) -> dict:
    """Часть без base64 — для журнала, событий и снимков истории."""
    return {k: part[k] for k in META_KEYS if k in part}


def hydrate(part: dict) -> dict:
    """Вернуть base64 по ref; файла нет — честная текстовая пометка."""
    if part.get("data"):
        return part
    ref = str(part.get("ref") or "")
    try:
        data = Path(ref).read_bytes() if ref else b""
    except OSError:
        data = b""
    if not data:
        return {"type": "text", "text": "[картинка " + str(part.get("name") or ref)
                + " пропала: файла больше нет]"}
    return dict(part, data=base64.b64encode(data).decode("ascii"))


def _map_message(message: dict, fn) -> dict:
    out = dict(message)
    content = message.get("content")
    if isinstance(content, list):
        out["content"] = [fn(p) if is_image(p) else p for p in content]
    if message.get("images"):
        out["images"] = [fn(p) for p in message["images"] if is_image(p)]
    return out


def strip_history(messages: list) -> list:
    return [_map_message(m, strip) for m in messages]


def hydrate_history(messages: list) -> list:
    out = []
    for m in messages:
        m = _map_message(m, hydrate)
        # Пропавшая картинка инструмента стала текстом — в images ей не место.
        if m.get("images"):
            lost = [p for p in m["images"] if not is_image(p)]
            m["images"] = [p for p in m["images"] if is_image(p)]
            if lost:
                m["content"] = str(m.get("content") or "") + "\n" + "\n".join(p["text"] for p in lost)
            if not m["images"]:
                del m["images"]
        out.append(m)
    return out


def message_images(message: dict) -> list:
    """Все картинки сообщения: и в content, и в images результата тула."""
    found = []
    content = message.get("content")
    if isinstance(content, list):
        found += [p for p in content if is_image(p)]
    found += [p for p in message.get("images") or [] if is_image(p)]
    return found


def human_size(n: int) -> str:
    if n >= 1024 * 1024:
        return str(round(n / 1024 / 1024, 1)).replace(".", ",") + " МБ"
    if n >= 1024:
        return str(round(n / 1024)) + " КБ"
    return str(n) + " Б"


def label(part: dict) -> str:
    """«shot.png · 1280×720 · 240 КБ» — для ленты и пометок."""
    bits = [str(part.get("name") or "картинка")]
    if part.get("width") and part.get("height"):
        bits.append(str(part["width"]) + "×" + str(part["height"]))
    if part.get("bytes"):
        bits.append(human_size(int(part["bytes"])))
    return " · ".join(bits)
