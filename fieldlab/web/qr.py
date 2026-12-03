"""
Minimal, dependency-free QR Code encoder (byte mode, error correction level M, versions 1-10).

Used to show the phone pairing URL as a scannable code on the computer screen, without any
network access or extra pip packages (handy outdoors). Follows the structure of the ISO/IEC 18004
reference algorithm (as popularised by Project Nayuki's QR Code generator).
"""
from __future__ import annotations

from typing import List

# Error correction level M, indexed by version (index 0 unused)
_ECC_PER_BLOCK_M = [-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26]
_NUM_BLOCKS_M = [-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5]
_ALIGN_POS = [
    [], [], [6, 18], [6, 22], [6, 26], [6, 30], [6, 34],
    [6, 22, 38], [6, 24, 42], [6, 26, 46], [6, 28, 50],
]
_FORMAT_BITS_M = 0  # L=1, M=0, Q=3, H=2
MAX_VERSION = 10


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z & 0xFF


def _rs_divisor(degree: int) -> List[int]:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data: List[int], divisor: List[int]) -> List[int]:
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


def _num_raw_modules(ver: int) -> int:
    result = (16 * ver + 128) * ver + 64
    if ver >= 2:
        num_align = ver // 7 + 2
        result -= (25 * num_align - 10) * num_align - 55
        if ver >= 7:
            result -= 36
    return result


def _num_data_codewords(ver: int) -> int:
    return _num_raw_modules(ver) // 8 - _ECC_PER_BLOCK_M[ver] * _NUM_BLOCKS_M[ver]


class QrCode:
    def __init__(self, data: bytes):
        ver = 0
        for v in range(1, MAX_VERSION + 1):
            count_bits = 8 if v <= 9 else 16
            if 4 + count_bits + len(data) * 8 <= _num_data_codewords(v) * 8:
                ver = v
                break
        if ver == 0:
            raise ValueError("Data too long for QR versions 1-10")
        self.version = ver
        self.size = ver * 4 + 17

        # --- Bit stream ---
        bits: List[int] = []

        def append(val: int, n: int) -> None:
            for i in reversed(range(n)):
                bits.append((val >> i) & 1)

        append(0b0100, 4)
        append(len(data), 8 if ver <= 9 else 16)
        for b in data:
            append(b, 8)
        capacity = _num_data_codewords(ver) * 8
        append(0, min(4, capacity - len(bits)))
        append(0, (-len(bits)) % 8)
        pad = 0xEC
        while len(bits) < capacity:
            append(pad, 8)
            pad ^= 0xEC ^ 0x11
        codewords = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]

        # --- Error correction + interleaving ---
        num_blocks = _NUM_BLOCKS_M[ver]
        ecc_len = _ECC_PER_BLOCK_M[ver]
        raw_codewords = _num_raw_modules(ver) // 8
        num_short = num_blocks - raw_codewords % num_blocks
        short_len = raw_codewords // num_blocks
        divisor = _rs_divisor(ecc_len)
        blocks: List[List[int]] = []
        k = 0
        for i in range(num_blocks):
            dat_len = short_len - ecc_len + (0 if i < num_short else 1)
            dat = codewords[k:k + dat_len]
            k += dat_len
            ecc = _rs_remainder(dat, divisor)
            if i < num_short:
                dat = dat + [0]
            blocks.append(dat + ecc)
        all_codewords: List[int] = []
        for i in range(len(blocks[0])):
            for j, blk in enumerate(blocks):
                if i != short_len - ecc_len or j >= num_short:
                    all_codewords.append(blk[i])

        # --- Module placement ---
        n = self.size
        self.modules = [[False] * n for _ in range(n)]
        self._is_func = [[False] * n for _ in range(n)]
        self._draw_function_patterns()
        self._draw_codewords(all_codewords)

        best_mask, best_penalty = 0, None
        for mask in range(8):
            self._apply_mask(mask)
            self._draw_format_bits(mask)
            penalty = self._penalty()
            if best_penalty is None or penalty < best_penalty:
                best_mask, best_penalty = mask, penalty
            self._apply_mask(mask)  # undo (XOR)
        self._apply_mask(best_mask)
        self._draw_format_bits(best_mask)

    # -- drawing helpers --
    def _set_func(self, x: int, y: int, dark: bool) -> None:
        self.modules[y][x] = dark
        self._is_func[y][x] = True

    def _draw_function_patterns(self) -> None:
        n = self.size
        for i in range(n):
            self._set_func(6, i, i % 2 == 0)
            self._set_func(i, 6, i % 2 == 0)
        for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < n and 0 <= y < n:
                        self._set_func(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        pos = _ALIGN_POS[self.version]
        last = len(pos) - 1
        for i, ay in enumerate(pos):
            for j, ax in enumerate(pos):
                if (i == 0 and j == 0) or (i == 0 and j == last) or (i == last and j == 0):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self._set_func(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)
        self._draw_format_bits(0)  # reserve area
        if self.version >= 7:
            rem = self.version
            for _ in range(12):
                rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
            vbits = self.version << 12 | rem
            for i in range(18):
                bit = ((vbits >> i) & 1) == 1
                a, b = n - 11 + i % 3, i // 3
                self._set_func(a, b, bit)
                self._set_func(b, a, bit)

    def _draw_format_bits(self, mask: int) -> None:
        data = _FORMAT_BITS_M << 3 | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = (data << 10 | rem) ^ 0x5412

        def bit(i: int) -> bool:
            return ((bits >> i) & 1) == 1

        n = self.size
        for i in range(6):
            self._set_func(8, i, bit(i))
        self._set_func(8, 7, bit(6))
        self._set_func(8, 8, bit(7))
        self._set_func(7, 8, bit(8))
        for i in range(9, 15):
            self._set_func(14 - i, 8, bit(i))
        for i in range(8):
            self._set_func(n - 1 - i, 8, bit(i))
        for i in range(8, 15):
            self._set_func(8, n - 15 + i, bit(i))
        self._set_func(8, n - 8, True)

    def _draw_codewords(self, data: List[int]) -> None:
        n = self.size
        i = 0
        right = n - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(n):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = n - 1 - vert if upward else vert
                    if not self._is_func[y][x] and i < len(data) * 8:
                        self.modules[y][x] = ((data[i >> 3] >> (7 - (i & 7))) & 1) == 1
                        i += 1
            right -= 2

    def _apply_mask(self, mask: int) -> None:
        masks = [
            lambda x, y: (x + y) % 2 == 0,
            lambda x, y: y % 2 == 0,
            lambda x, y: x % 3 == 0,
            lambda x, y: (x + y) % 3 == 0,
            lambda x, y: (x // 3 + y // 2) % 2 == 0,
            lambda x, y: x * y % 2 + x * y % 3 == 0,
            lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
            lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
        ]
        fn = masks[mask]
        for y in range(self.size):
            for x in range(self.size):
                if not self._is_func[y][x] and fn(x, y):
                    self.modules[y][x] = not self.modules[y][x]

    def _penalty(self) -> int:
        """Simplified ISO penalty (runs, 2x2 blocks, dark balance) to choose a readable mask."""
        n = self.size
        m = self.modules
        score = 0
        for line_getter in (lambda a, b: m[a][b], lambda a, b: m[b][a]):
            for a in range(n):
                run_color, run_len = None, 0
                for b in range(n):
                    c = line_getter(a, b)
                    if c == run_color:
                        run_len += 1
                        if run_len == 5:
                            score += 3
                        elif run_len > 5:
                            score += 1
                    else:
                        run_color, run_len = c, 1
        for y in range(n - 1):
            for x in range(n - 1):
                c = m[y][x]
                if c == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    score += 3
        dark = sum(row.count(True) for row in m)
        total = n * n
        k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
        score += max(0, k) * 10
        return score


def qr_svg(text: str, module_px: int = 10, border: int = 4) -> str:
    """Render `text` as a standalone black-on-white SVG QR code."""
    qr = QrCode(text.encode("utf-8"))
    dim = qr.size + border * 2
    parts = []
    for y in range(qr.size):
        for x in range(qr.size):
            if qr.modules[y][x]:
                parts.append(f"M{x + border},{y + border}h1v1h-1z")
    px = dim * module_px
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" width="{px}" height="{px}" '
        f'shape-rendering="crispEdges"><rect width="100%" height="100%" fill="#ffffff"/>'
        f'<path d="{"".join(parts)}" fill="#000000"/></svg>'
    )
