"""Deterministic binary plate samples used by tests, benchmarks and the UI.

Content families:
* ``lineart``   - hand-drawn-style line plate (house, sun, tree, figure, text)
* ``scanned``   - shape sheet subjected to scan-like rotation and speckle noise
* ``random``    - iid random binary field (incompressible worst case)
* ``random_sparse`` - low-density random ink
* ``white`` / ``black`` - constant plates
* ``alternating`` - one-pixel horizontal runs (shortest possible runs)
* ``checker``   - checkerboard (every edge every row, inverted reference)
"""

from __future__ import annotations

import math
import random

from .plate import Plate, BLACK, WHITE

W, H = 320, 240

# 5x7 bitmap font, '#' = ink.
FONT: dict[str, list[str]] = {
    "A": [".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"],
    "B": ["####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."],
    "C": [".####", "#....", "#....", "#....", "#....", "#....", ".####"],
    "D": ["####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."],
    "E": ["#####", "#....", "#....", "####.", "#....", "#....", "#####"],
    "F": ["#####", "#....", "#....", "####.", "#....", "#....", "#...."],
    "G": [".####", "#....", "#....", "#.###", "#...#", "#...#", ".###."],
    "H": ["#...#", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"],
    "I": ["#####", "..#..", "..#..", "..#..", "..#..", "..#..", "#####"],
    "J": ["..###", "...#.", "...#.", "...#.", "...#.", "#..#.", ".##.."],
    "K": ["#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"],
    "L": ["#....", "#....", "#....", "#....", "#....", "#....", "#####"],
    "M": ["#...#", "##.##", "#.#.#", "#.#.#", "#...#", "#...#", "#...#"],
    "N": ["#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"],
    "O": [".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."],
    "P": ["####.", "#...#", "#...#", "####.", "#....", "#....", "#...."],
    "Q": [".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"],
    "R": ["####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"],
    "S": [".####", "#....", "#....", ".###.", "....#", "....#", "####."],
    "T": ["#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."],
    "U": ["#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."],
    "V": ["#...#", "#...#", "#...#", "#...#", "#...#", ".#.#.", "..#.."],
    "W": ["#...#", "#...#", "#...#", "#.#.#", "#.#.#", "##.##", "#...#"],
    "X": ["#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"],
    "Y": ["#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."],
    "Z": ["#####", "....#", "...#.", "..#..", ".#...", "#....", "#####"],
    "0": [".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."],
    "1": ["..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."],
    "2": [".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"],
    "3": ["#####", "...#.", "..#..", "...#.", "....#", "#...#", ".###."],
    "4": ["...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."],
    "5": ["#####", "#....", "####.", "....#", "....#", "#...#", ".###."],
    "6": [".###.", "#....", "#....", "####.", "#...#", "#...#", ".###."],
    "7": ["#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."],
    "8": [".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."],
    "9": [".###.", "#...#", "#...#", ".####", "....#", "....#", ".###."],
    " ": ["....."] * 7,
    ".": [".....", ".....", ".....", ".....", ".....", ".##..", ".##.."],
    "-": [".....", ".....", ".....", "#####", ".....", ".....", "....."],
    "!": ["..#..", "..#..", "..#..", "..#..", "..#..", ".....", "..#.."],
    "/": ["....#", "....#", "...#.", "..#..", ".#...", "#....", "#...."],
    ":": [".....", ".##..", ".##..", ".....", ".##..", ".##..", "....."],
    "(": ["..#..", ".#...", "#....", "#....", "#....", ".#...", "..#.."],
    ")": ["..#..", "...#.", "....#", "....#", "....#", "...#.", "..#.."],
}


# ---------------------------------------------------------------------------
# Drawing primitives
# ---------------------------------------------------------------------------


def _plot(p: Plate, x: int, y: int, color: int = BLACK) -> None:
    if 0 <= x < p.width and 0 <= y < p.height:
        p.set(x, y, color)


def draw_line(p: Plate, x0: int, y0: int, x1: int, y1: int, color: int = BLACK) -> None:
    dx = abs(x1 - x0)
    dy = -abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    err = dx + dy
    while True:
        _plot(p, x0, y0, color)
        if x0 == x1 and y0 == y1:
            break
        e2 = 2 * err
        if e2 >= dy:
            err += dy
            x0 += sx
        if e2 <= dx:
            err += dx
            y0 += sy


def draw_rect(
    p: Plate, x0: int, y0: int, x1: int, y1: int, fill: bool = False, color: int = BLACK
) -> None:
    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    if fill:
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                _plot(p, x, y, color)
    else:
        draw_line(p, x0, y0, x1, y0, color)
        draw_line(p, x0, y1, x1, y1, color)
        draw_line(p, x0, y0, x0, y1, color)
        draw_line(p, x1, y0, x1, y1, color)


def circle(p: Plate, cx: int, cy: int, r: int, fill: bool = False, color: int = BLACK) -> None:
    if fill:
        for y in range(-r, r + 1):
            span = math.isqrt(max(0, r * r - y * y))
            draw_line(p, cx - span, cy + y, cx + span, cy + y, color)
        return
    x, y = r, 0
    err = 3 - 2 * r
    while x >= y:
        for px, py in (
            (cx + x, cy + y), (cx + y, cy + x), (cx - y, cy + x), (cx - x, cy + y),
            (cx - x, cy - y), (cx - y, cy - x), (cx + y, cy - x), (cx + x, cy - y),
        ):
            _plot(p, px, py, color)
        if err < 0:
            err += 2 * y + 1
        else:
            err += 2 * (y - x) + 1
            x -= 1
        y += 1


def draw_polygon(
    p: Plate, pts: list[tuple[int, int]], fill: bool = False, color: int = BLACK
) -> None:
    if not pts:
        return
    if fill:
        ys = [y for _, y in pts]
        for y in range(min(ys), max(ys) + 1):
            xs: list[int] = []
            for i in range(len(pts)):
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % len(pts)]
                if (y1 <= y < y2) or (y2 <= y < y1):
                    t = (y - y1) / (y2 - y1)
                    xs.append(int(round(x1 + t * (x2 - x1))))
            xs.sort()
            for i in range(0, len(xs) - 1, 2):
                draw_line(p, xs[i], y, xs[i + 1], y, color)
    else:
        for i in range(len(pts)):
            draw_line(p, *pts[i], *pts[(i + 1) % len(pts)], color=color)


def draw_text(
    p: Plate, x: int, y: int, text: str, scale: int = 1, color: int = BLACK
) -> int:
    cx = x
    for ch in text.upper():
        glyph = FONT.get(ch, FONT[" "])
        for gy, row in enumerate(glyph):
            for gx, cell in enumerate(row):
                if cell == "#":
                    draw_rect(
                        p,
                        cx + gx * scale,
                        y + gy * scale,
                        cx + (gx + 1) * scale - 1,
                        y + (gy + 1) * scale - 1,
                        fill=True,
                        color=color,
                    )
        cx += 6 * scale
    return cx - x


def rotate_nearest(p: Plate, angle_deg: float, fill: int = WHITE) -> Plate:
    a = math.radians(angle_deg)
    ca, sa = math.cos(a), math.sin(a)
    out = Plate(p.width, p.height)
    cx, cy = (p.width - 1) / 2.0, (p.height - 1) / 2.0
    for y in range(p.height):
        for x in range(p.width):
            dx, dy = x - cx, y - cy
            sx = cx + dx * ca + dy * sa
            sy = cy - dx * sa + dy * ca
            ix, iy = int(round(sx)), int(round(sy))
            if 0 <= ix < p.width and 0 <= iy < p.height:
                out.set(x, y, p.get(ix, iy))
            else:
                out.set(x, y, fill)
    return out


def add_speckle(p: Plate, seed: int, density: float = 0.012, block_noise: int = 0) -> Plate:
    rng = random.Random(seed)
    for i in range(p.width * p.height):
        if rng.random() < density:
            p.pixels[i] = BLACK if rng.random() < 0.85 else WHITE
    for _ in range(block_noise):
        x = rng.randrange(p.width)
        y = rng.randrange(p.height)
        s = rng.choice((1, 2, 3))
        for dy in range(s):
            for dx in range(s):
                if rng.random() < 0.7:
                    _plot(p, x + dx, y + dy, BLACK)
    return p


# ---------------------------------------------------------------------------
# Content families
# ---------------------------------------------------------------------------


def all_white(width: int = W, height: int = H) -> Plate:
    return Plate(width, height)


def all_black(width: int = W, height: int = H) -> Plate:
    p = Plate(width, height)
    for i in range(len(p.pixels)):
        p.pixels[i] = BLACK
    return p


def alternating(width: int = W, height: int = H) -> Plate:
    """Every row is ``0101...``: run lengths are all exactly 1."""
    return horizontal_stripes(width, height)


def horizontal_stripes(width: int = W, height: int = H) -> Plate:
    """Vertical 1-pixel stripes shared by every row (short runs, stable ref)."""
    p = Plate(width, height)
    for y in range(height):
        for x in range(width):
            p.set(x, y, x & 1)
    return p


def checkerboard(width: int = W, height: int = H) -> Plate:
    p = Plate(width, height)
    for y in range(height):
        for x in range(width):
            p.set(x, y, (x + y) & 1)
    return p


def lineart(seed: int = 7, width: int = W, height: int = H) -> Plate:
    """Homemade line plate: framed scene with labels."""
    p = Plate(width, height)
    rng = random.Random(seed)

    draw_rect(p, 4, 4, width - 5, height - 5)
    draw_text(p, 14, 12, "BPL LINE ART", scale=2)
    draw_text(p, width - 96, 16, "FIG.1", scale=1)

    ground = 202
    draw_line(p, 12, ground, width - 12, ground)
    # small ground ticks
    for x in range(20, width - 20, 14):
        draw_line(p, x, ground, x - 4, ground + 5)

    # house
    draw_rect(p, 58, 118, 152, ground)
    draw_polygon(p, [(48, 120), (105, 68), (162, 120)])
    draw_rect(p, 128, 82, 142, 112)  # chimney
    draw_rect(p, 94, 158, 118, ground)  # door
    draw_line(p, 106, 158, 106, ground)
    _plot(p, 113, 180)
    draw_rect(p, 70, 132, 90, 152)  # window
    draw_line(p, 80, 132, 80, 152)
    draw_line(p, 70, 142, 90, 142)
    draw_rect(p, 122, 132, 142, 152)
    draw_line(p, 132, 132, 132, 152)
    draw_line(p, 122, 142, 142, 142)
    draw_text(p, 66, ground + 8, "HOME", scale=1)

    # sun with rays
    sx, sy, sr = 252, 62, 20
    circle(p, sx, sy, sr)
    for k in range(8):
        a = k * math.pi / 4 + 0.2
        x0 = sx + int((sr + 4) * math.cos(a))
        y0 = sy + int((sr + 4) * math.sin(a))
        x1 = sx + int((sr + 13) * math.cos(a))
        y1 = sy + int((sr + 13) * math.sin(a))
        draw_line(p, x0, y0, x1, y1)

    # tree
    draw_rect(p, 214, 150, 228, ground)
    circle(p, 221, 128, 24)
    circle(p, 200, 146, 17)
    circle(p, 242, 146, 17)
    draw_line(p, 221, 150, 221, 120)

    # stick figure
    fx, fy = 176, 168
    circle(p, fx, fy - 12, 8)
    draw_line(p, fx, fy - 4, fx, fy + 14)
    draw_line(p, fx - 12, fy + 2, fx + 12, fy + 2)
    draw_line(p, fx, fy + 14, fx - 10, ground)
    draw_line(p, fx, fy + 14, fx + 10, ground)

    # a few hand-drawn-style hatching strokes on the roof
    for i in range(6):
        x = 66 + i * 12 + rng.randint(-2, 2)
        draw_line(p, x, 112 - (i % 3) * 4, x + 10, 120)

    draw_text(p, 14, height - 18, "RUN + EDGE REF", scale=1)
    return p


def scanned_shapes(seed: int = 11, width: int = W, height: int = H) -> Plate:
    """Shape sheet then scan degradation: skew rotation + speckle."""
    p = Plate(width, height)
    draw_rect(p, 6, 6, width - 7, height - 7)
    draw_text(p, 12, 12, "SCAN SHAPES", scale=1)

    circle(p, 74, 86, 34, fill=True)
    draw_polygon(p, [(176, 52), (252, 150), (118, 150)])
    draw_rect(p, 196, 168, 292, 214, fill=True)

    # five-point star (outline)
    cx, cy, ro, ri = 96, 182, 28, 12
    star = []
    for k in range(10):
        r = ro if k % 2 == 0 else ri
        a = -math.pi / 2 + k * math.pi / 5
        star.append((cx + int(r * math.cos(a)), cy + int(r * math.sin(a))))
    draw_polygon(p, star, fill=True)

    circle(p, 250, 70, 18)
    draw_rect(p, 120, 176, 150, 206)
    draw_line(p, 120, 176, 150, 206)
    draw_line(p, 150, 176, 120, 206)

    p = rotate_nearest(p, -2.2, fill=WHITE)
    add_speckle(p, seed=seed, density=0.010, block_noise=14)
    rng = random.Random(seed + 1)
    # occasional broken scan row specks
    for _ in range(26):
        y = rng.randrange(10, height - 10)
        x = rng.randrange(10, width - 10)
        draw_line(p, x, y, x + rng.randrange(2, 8), y, BLACK)
    return p


def random_binary(seed: int = 1, width: int = W, height: int = H, density: float = 0.5) -> Plate:
    rng = random.Random(seed)
    p = Plate(width, height)
    for i in range(width * height):
        p.pixels[i] = BLACK if rng.random() < density else WHITE
    return p


REGISTRY: list[dict] = [
    {"id": "lineart", "name": "自制线稿", "desc": "房屋/太阳/树/人物与点阵文字，含长游程与稳定边缘", "family": "lineart"},
    {"id": "scanned", "name": "扫描形状", "desc": "几何形状经倾斜旋转、斑点噪声与断行，边缘含噪声", "family": "scanned"},
    {"id": "random", "name": "随机二值图", "desc": "50% 密度独立随机像素，近乎不可压缩", "family": "random"},
    {"id": "random_sparse", "name": "稀疏随机墨点", "desc": "约 8% 黑色随机像素，短游程与孤立点", "family": "random"},
    {"id": "checker", "name": "棋盘格", "desc": "每行每像素交替，行间边缘位置相同、起始色翻转", "family": "extreme"},
    {"id": "alternating", "name": "极短交替游程", "desc": "每行 0101 交替，游程长度全部为 1", "family": "extreme"},
    {"id": "white", "name": "全白图版", "desc": "整版白色，空边缘序列", "family": "extreme"},
    {"id": "black", "name": "全黑图版", "desc": "整版黑色，单条长游程", "family": "extreme"},
]


def list_samples() -> list[dict]:
    return [dict(s) for s in REGISTRY]


def get_sample(sid: str, seed: int | None = None) -> Plate:
    if sid == "lineart":
        return lineart(seed=seed if seed is not None else 7)
    if sid == "scanned":
        return scanned_shapes(seed=seed if seed is not None else 11)
    if sid == "random":
        return random_binary(seed=seed if seed is not None else 1, density=0.5)
    if sid == "random_sparse":
        return random_binary(seed=seed if seed is not None else 2, density=0.08)
    if sid == "checker":
        return checkerboard()
    if sid == "alternating":
        return horizontal_stripes()
    if sid == "white":
        return all_white()
    if sid == "black":
        return all_black()
    raise KeyError(f"unknown sample {sid!r}")
