"""QR-код для ссылки сопряжения: кодировщик и рисунок полублоками.

Стандартной библиотеки хватает: байтовый режим, уровень коррекции M,
версии 1–20 (ссылка с токеном — 60–120 байт, это версии 4–6). Алгоритм —
по ISO/IEC 18004 в изложении Nayuki (Reed–Solomon над GF(256), маски со
штрафами). Терминал рисует светлые модули символами, тёмные — фоном:
на тёмной теме это и есть правильная полярность «тёмное на светлом».
"""

from __future__ import annotations

# Индекс — версия; 0 не используется.
_ECC_PER_BLOCK = {
    "L": (-1, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28),
    "M": (-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26),
}
_BLOCKS = {
    "L": (-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8),
    "M": (-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16),
}
_FORMAT_ECL = {"L": 1, "M": 0}
MAX_VERSION = 20


def _raw_modules(ver: int) -> int:
    result = (16 * ver + 128) * ver + 64
    if ver >= 2:
        align = ver // 7 + 2
        result -= (25 * align - 10) * align - 55
        if ver >= 7:
            result -= 36
    return result


def _data_codewords(ver: int, ecl: str) -> int:
    return _raw_modules(ver) // 8 - _ECC_PER_BLOCK[ecl][ver] * _BLOCKS[ecl][ver]


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree: int) -> list:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data: list, divisor: list) -> list:
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


def _codewords(data: bytes, ver: int, ecl: str) -> list:
    bits: list = []

    def put(value: int, n: int) -> None:
        bits.extend((value >> i) & 1 for i in reversed(range(n)))

    put(0b0100, 4)
    put(len(data), 8 if ver <= 9 else 16)
    for b in data:
        put(b, 8)
    capacity = _data_codewords(ver, ecl) * 8
    put(0, min(4, capacity - len(bits)))
    put(0, -len(bits) % 8)
    pad = 0xEC
    while len(bits) < capacity:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]

    nblocks = _BLOCKS[ecl][ver]
    ecc_len = _ECC_PER_BLOCK[ecl][ver]
    raw = _raw_modules(ver) // 8
    nshort = nblocks - raw % nblocks
    short_len = raw // nblocks
    divisor = _rs_divisor(ecc_len)
    blocks, k = [], 0
    for i in range(nblocks):
        size = short_len - ecc_len + (0 if i < nshort else 1)
        dat = words[k:k + size]
        k += size
        ecc = _rs_remainder(dat, divisor)
        if i < nshort:
            dat = dat + [0]  # место под байт, которого у короткого блока нет
        blocks.append(dat + ecc)
    out = []
    for i in range(len(blocks[0])):
        for j, blk in enumerate(blocks):
            if i != short_len - ecc_len or j >= nshort:
                out.append(blk[i])
    return out


class _Grid:
    def __init__(self, ver: int):
        self.ver = ver
        self.size = ver * 4 + 17
        self.dark = [[False] * self.size for _ in range(self.size)]
        self.func = [[False] * self.size for _ in range(self.size)]

    def fset(self, x: int, y: int, dark: bool) -> None:
        self.dark[y][x] = bool(dark)
        self.func[y][x] = True

    def draw_functions(self) -> None:
        n = self.size
        for i in range(n):
            self.fset(6, i, i % 2 == 0)
            self.fset(i, 6, i % 2 == 0)
        for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < n and 0 <= y < n:
                        self.fset(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        pos = self.align_positions()
        last = len(pos) - 1
        for i, a in enumerate(pos):
            for j, b in enumerate(pos):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self.fset(a + dx, b + dy, max(abs(dx), abs(dy)) != 1)
        self.draw_format("M", 0)  # заглушка: место занято, биты — после маски
        if self.ver >= 7:
            rem = self.ver
            for _ in range(12):
                rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
            bits = self.ver << 12 | rem
            for i in range(18):
                bit = (bits >> i) & 1
                a, b = n - 11 + i % 3, i // 3
                self.fset(a, b, bit)
                self.fset(b, a, bit)

    def align_positions(self) -> list:
        if self.ver == 1:
            return []
        count = self.ver // 7 + 2
        step = (self.ver * 8 + count * 3 + 5) // (count * 4 - 4) * 2
        result = [self.size - 7 - i * step for i in range(count - 1)] + [6]
        return list(reversed(result))

    def draw_format(self, ecl: str, mask: int) -> None:
        data = _FORMAT_ECL[ecl] << 3 | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = (data << 10 | rem) ^ 0x5412
        n = self.size

        def bit(i: int) -> bool:
            return (bits >> i) & 1 == 1

        for i in range(6):
            self.fset(8, i, bit(i))
        self.fset(8, 7, bit(6))
        self.fset(8, 8, bit(7))
        self.fset(7, 8, bit(8))
        for i in range(9, 15):
            self.fset(14 - i, 8, bit(i))
        for i in range(8):
            self.fset(n - 1 - i, 8, bit(i))
        for i in range(8, 15):
            self.fset(8, n - 15 + i, bit(i))
        self.fset(8, n - 8, True)

    def draw_codewords(self, words: list) -> None:
        n = self.size
        i = 0
        total = len(words) * 8
        right = n - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(n):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = n - 1 - vert if upward else vert
                    if not self.func[y][x] and i < total:
                        self.dark[y][x] = (words[i >> 3] >> (7 - (i & 7))) & 1 == 1
                        i += 1
            right -= 2

    def apply_mask(self, mask: int) -> None:
        for y in range(self.size):
            for x in range(self.size):
                if self.func[y][x]:
                    continue
                if mask == 0:
                    flip = (x + y) % 2 == 0
                elif mask == 1:
                    flip = y % 2 == 0
                elif mask == 2:
                    flip = x % 3 == 0
                elif mask == 3:
                    flip = (x + y) % 3 == 0
                elif mask == 4:
                    flip = (x // 3 + y // 2) % 2 == 0
                elif mask == 5:
                    flip = x * y % 2 + x * y % 3 == 0
                elif mask == 6:
                    flip = (x * y % 2 + x * y % 3) % 2 == 0
                else:
                    flip = ((x + y) % 2 + x * y % 3) % 2 == 0
                if flip:
                    self.dark[y][x] = not self.dark[y][x]

    def penalty(self) -> int:
        # Упрощённый штраф (без поиска ложных искателей): длинные полосы,
        # квадраты 2×2 и перекос тёмного. Любая маска даёт рабочий код —
        # штраф лишь помогает камере.
        n, g, score = self.size, self.dark, 0
        lines = [row for row in g] + [[g[y][x] for y in range(n)] for x in range(n)]
        for line in lines:
            run, prev = 0, None
            for cell in line:
                if cell == prev:
                    run += 1
                else:
                    if run >= 5:
                        score += run - 2
                    run, prev = 1, cell
            if run >= 5:
                score += run - 2
        for y in range(n - 1):
            for x in range(n - 1):
                c = g[y][x]
                if c == g[y][x + 1] == g[y + 1][x] == g[y + 1][x + 1]:
                    score += 3
        dark = sum(sum(row) for row in g)
        score += abs(dark * 20 - n * n * 10) // (n * n) * 10
        return score


def encode(text: str, ecl: str = "M") -> list:
    """Матрица модулей: список строк, True — тёмный модуль."""
    data = text.encode("utf-8")
    for ver in range(1, MAX_VERSION + 1):
        head = 4 + (8 if ver <= 9 else 16)
        if head + len(data) * 8 <= _data_codewords(ver, ecl) * 8:
            break
    else:
        raise ValueError("слишком длинно для QR: " + str(len(data)) + " байт")
    words = _codewords(data, ver, ecl)
    best, best_score = None, None
    for mask in range(8):
        grid = _Grid(ver)
        grid.draw_functions()
        grid.draw_codewords(words)
        grid.apply_mask(mask)
        grid.draw_format(ecl, mask)
        score = grid.penalty()
        if best_score is None or score < best_score:
            best, best_score = grid, score
    return best.dark


def render(matrix: list, *, quiet: int = 2, light_on_dark: bool = True) -> list:
    """Строки полублоками: две строки модулей на строку терминала."""
    n = len(matrix)
    size = n + quiet * 2

    def light(x: int, y: int) -> bool:
        x, y = x - quiet, y - quiet
        dark = 0 <= x < n and 0 <= y < n and matrix[y][x]
        return (not dark) if light_on_dark else dark

    glyphs = {(True, True): "█", (True, False): "▀", (False, True): "▄", (False, False): " "}
    out = []
    for y in range(0, size, 2):
        out.append("".join(glyphs[(light(x, y), y + 1 < size and light(x, y + 1))]
                           for x in range(size)))
    return out


def width(text: str, quiet: int = 2) -> int:
    return len(encode(text)) + quiet * 2
