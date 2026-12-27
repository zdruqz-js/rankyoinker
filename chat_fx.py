"""Chat-Animationen fuer VALORANT (RankYoinker 2.7.5, Untertitel-Layout 2.7.6).

Pixel-Art, Block-Schrift und Abspiel-Logik stammen aus "valorant-chat-bot" von dsk.wtf
(github.com/sigil-star/valorant-chat-bot, Teammitglied von RankYoinker - mit Erlaubnis
uebernommen) und sind hier zu einem Modul ohne asyncio zusammengefasst. Neu fuer RankYoinker:
;ry, ;defuse, ;ult, ;op, ;rank, ;session.

Prinzip: Jede Animation ist EINE Chat-Nachricht, die mit derselben Nachrichten-id immer wieder
neu geschickt wird - VALORANT ersetzt dann den Inhalt (wie "bearbeiten"). Der Dienst
(vry_log_server.py, _ChatFx) schickt die Bilder ueber den Chat-Proxy des Online-Status.

VALORANTs Chat-Schrift ist proportional; nur die Blockzeichen █ ▓ ▒ ░ sind gleich breit.
Deshalb wird alles auf einem Raster aus diesen Zeichen gezeichnet:
    '#' -> █   '=' -> ▓   '+' -> ▒   '.' -> ░ (Hintergrund)
Grenzen (gemessen von dsk.wtf im Live-Match, Dez. 2026): ~27 Bloecke je Chatzeile (wir nehmen 26),
~13 Zeilen sichtbar, < ~500 Zeichen je Nachricht, Riot verwirft zu schnelle Aenderungen ->
hoechstens 40 Aenderungen je Animation, Banner 16.

Nur Standardbibliothek, Python 3.10 (eingebettetes Python des Installers).
"""

from __future__ import annotations

import math
import random
from typing import Callable

# ═════════════════════════════ Block-Schrift (font.py) ═════════════════════════════

# 5-row glyphs. Each string is one row; '#' = on, '.' = off.
# Designed ~5px tall so chat stays readable and under wrap limits.
_GLYPHS_5: dict[str, list[str]] = {
    " ": [".....", ".....", ".....", ".....", "....."],
    "A": [".###.", "#...#", "#####", "#...#", "#...#"],
    "B": ["####.", "#...#", "####.", "#...#", "####."],
    "C": [".####", "#....", "#....", "#....", ".####"],
    "D": ["####.", "#...#", "#...#", "#...#", "####."],
    "E": ["#####", "#....", "####.", "#....", "#####"],
    "F": ["#####", "#....", "####.", "#....", "#...."],
    "G": [".####", "#....", "#.###", "#...#", ".###."],
    "H": ["#...#", "#...#", "#####", "#...#", "#...#"],
    "I": ["#####", "..#..", "..#..", "..#..", "#####"],
    "J": ["..###", "...#.", "...#.", "#..#.", ".##.."],
    "K": ["#...#", "#..#.", "###..", "#..#.", "#...#"],
    "L": ["#....", "#....", "#....", "#....", "#####"],
    "M": ["#...#", "##.##", "#.#.#", "#...#", "#...#"],
    "N": ["#...#", "##..#", "#.#.#", "#..##", "#...#"],
    "O": [".###.", "#...#", "#...#", "#...#", ".###."],
    "P": ["####.", "#...#", "####.", "#....", "#...."],
    "Q": [".###.", "#...#", "#...#", "#..#.", ".##.#"],
    "R": ["####.", "#...#", "####.", "#..#.", "#...#"],
    "S": [".####", "#....", ".###.", "....#", "####."],
    "T": ["#####", "..#..", "..#..", "..#..", "..#.."],
    "U": ["#...#", "#...#", "#...#", "#...#", ".###."],
    "V": ["#...#", "#...#", "#...#", ".#.#.", "..#.."],
    "W": ["#...#", "#...#", "#.#.#", "##.##", "#...#"],
    "X": ["#...#", ".#.#.", "..#..", ".#.#.", "#...#"],
    "Y": ["#...#", ".#.#.", "..#..", "..#..", "..#.."],
    "Z": ["#####", "...#.", "..#..", ".#...", "#####"],
    "0": [".###.", "#..##", "#.#.#", "##..#", ".###."],
    "1": ["..#..", ".##..", "..#..", "..#..", ".###."],
    "2": [".###.", "#...#", "..##.", ".#...", "#####"],
    "3": ["####.", "....#", "..##.", "....#", "####."],
    "4": ["#..#.", "#..#.", "#####", "...#.", "...#."],
    "5": ["#####", "#....", "####.", "....#", "####."],
    "6": [".###.", "#....", "####.", "#...#", ".###."],
    "7": ["#####", "....#", "...#.", "..#..", "..#.."],
    "8": [".###.", "#...#", ".###.", "#...#", ".###."],
    "9": [".###.", "#...#", ".####", "....#", ".###."],
    "<": ["..#..", ".#...", "#....", ".#...", "..#.."],
    ">": ["..#..", "...#.", "....#", "...#.", "..#.."],
    "!": ["..#..", "..#..", "..#..", ".....", "..#.."],
    "?": [".###.", "#...#", "..##.", ".....", "..#.."],
    ".": [".....", ".....", ".....", ".....", "..#.."],
    ",": [".....", ".....", ".....", "..#..", ".#..."],
    ":": [".....", "..#..", ".....", "..#..", "....."],
    "-": [".....", ".....", "#####", ".....", "....."],
    "_": [".....", ".....", ".....", ".....", "#####"],
    "+": [".....", "..#..", "#####", "..#..", "....."],
    "=": [".....", "#####", ".....", "#####", "....."],
    "*": [".....", ".#.#.", "..#..", ".#.#.", "....."],
    "/": ["....#", "...#.", "..#..", ".#...", "#...."],
    "\\": ["#....", ".#...", "..#..", "...#.", "....#"],
    "(": ["..##.", ".#...", ".#...", ".#...", "..##."],
    ")": [".##..", "...#.", "...#.", "...#.", ".##.."],
    "[": ["####.", "#....", "#....", "#....", "####."],
    "]": [".####", "....#", "....#", "....#", ".####"],
    "#": [".#.#.", "#####", ".#.#.", "#####", ".#.#."],
    "@": [".###.", "#.#.#", "#.###", "#....", ".####"],
    "'": ["..#..", "..#..", ".....", ".....", "....."],
    '"': ["#.#..", "#.#..", ".....", ".....", "....."],
}

# Heart as a dedicated glyph when we see "<3" as a unit is handled in render_text.
_HEART: list[str] = [
    ".#.#.",
    "#####",
    "#####",
    ".###.",
    "..#..",
]


def _normalize_tokens(text: str) -> list[str]:
    """Split text into glyph keys; treat '<3' as a heart token."""
    out: list[str] = []
    i = 0
    upper = text.upper()
    while i < len(upper):
        if upper[i : i + 2] == "<3":
            out.append("<3")
            i += 2
            continue
        out.append(upper[i])
        i += 1
    return out


def glyph_rows(token: str) -> list[str]:
    if token == "<3":
        return list(_HEART)
    return list(_GLYPHS_5.get(token, _GLYPHS_5["?"]))


# ═════════════════════════════ Pixel-Art (art.py) ═════════════════════════════

MAX_W = 26
MAX_H = 13  # the chat box shows ~13-15 lines; taller art gets its top cut off
PALETTE = {"#": "█", "=": "▓", "+": "▒", ".": "░"}

Grid = list[str]


# ── grid helpers ─────────────────────────────────────────────────────────


TEXT_ROW = "\x01"      # Zeile, die als normale Chatschrift unter das Bild kommt (siehe captioned)


def to_blocks(grid: Grid) -> list[str]:
    return [row[1:] if row[:1] == TEXT_ROW else "".join(PALETTE.get(c, "░") for c in row) for row in grid]


def width(grid: Grid) -> int:
    return max((len(r) for r in grid), default=0)


def pad(grid: Grid, w: int | None = None, *, top: int = 0, bottom: int = 0) -> Grid:
    """Center every row horizontally in `w` cells and add blank rows."""
    w = w or width(grid)
    out = []
    for r in grid:
        left = (w - len(r)) // 2
        out.append(("." * left + r).ljust(w, "."))
    blank = "." * w
    return [blank] * top + out + [blank] * bottom


def stack(*grids: Grid, gap: int = 1) -> Grid:
    w = max(width(g) for g in grids)
    out: Grid = []
    for i, g in enumerate(grids):
        if i and gap:
            out += ["." * w] * gap
        out += pad(g, w)
    return out


def hcat(a: Grid, b: Grid, gap: int = 1) -> Grid:
    h = max(len(a), len(b))
    a = pad(a) + ["." * width(a)] * (h - len(a))
    b = pad(b) + ["." * width(b)] * (h - len(b))
    return [ra + "." * gap + rb for ra, rb in zip(a, b)]


def scale2(grid: Grid) -> Grid:
    out: Grid = []
    for r in grid:
        wide = "".join(c * 2 for c in r)
        out += [wide, wide]
    return out


def invert(grid: Grid) -> Grid:
    swap = {"#": ".", ".": "#", "+": "=", "=": "+"}
    return ["".join(swap.get(c, c) for c in r) for r in grid]


def mirror(grid: Grid) -> Grid:
    return [r[::-1] for r in grid]


def shift(grid: Grid, dx: int, w: int) -> Grid:
    """Place `grid` at column dx inside a lane `w` wide (clips at both edges)."""
    out = []
    for r in grid:
        lane = ["."] * w
        for i, c in enumerate(r):
            x = dx + i
            if 0 <= x < w:
                lane[x] = c
        out.append("".join(lane))
    return out


def text_grid(text: str) -> Grid:
    """5-row block-letter text as a grid ('#'/'.')."""
    tokens = _normalize_tokens(text)
    if not tokens:
        return []
    rows = ["" for _ in range(5)]
    for i, t in enumerate(tokens):
        g = glyph_rows(t)
        for y in range(5):
            rows[y] += ("." if i else "") + g[y]
    return rows


def fit_text(text: str, *, allow_big: bool = True) -> Grid | None:
    """Largest rendering of `text` that fits MAX_W, or None if it can't fit."""
    g = text_grid(text)
    if not g:
        return None
    if allow_big and width(g) * 2 <= MAX_W:
        return scale2(g)
    if width(g) <= MAX_W:
        return g
    return None


def caption_grid(text: str) -> Grid | None:
    """Caption under a sprite: one or two lines of small block text, or None."""
    text = (text or "").strip()
    if not text:
        return None
    g = text_grid(text)
    if width(g) <= MAX_W:
        return g
    words = text.split()
    for cut in range(len(words) - 1, 0, -1):
        a, b = text_grid(" ".join(words[:cut])), text_grid(" ".join(words[cut:]))
        if width(a) <= MAX_W and width(b) <= MAX_W:
            return stack(a, b)
    return None


def with_caption(sprite: Grid, caption: str) -> Grid:
    cap = caption_grid(caption)
    return stack(sprite, cap) if cap else pad(sprite, top=0)


def _trim_rows(frames: list[Grid]) -> list[Grid]:
    """Leere Hintergrund-Zeilen oben/unten entfernen, die in ALLEN Bildern leer sind."""
    h = max(len(f) for f in frames)
    frames = [pad(f, top=0, bottom=h - len(f)) for f in frames]
    empty = [all(set(f[y]) <= {"."} for f in frames) for y in range(h)]
    top = next((y for y in range(h) if not empty[y]), 0)
    bot = next((y for y in range(h - 1, -1, -1) if not empty[y]), h - 1)
    return [f[top:bot + 1] for f in frames]


def _beside(frames: list[Grid], cap: Grid) -> list[Grid] | None:
    """Untertitel rechts neben die Figur (vertikal mittig), wenn die Breite reicht."""
    w = max(width(f) for f in frames)
    if w + 1 + width(cap) > MAX_W:
        return None
    h = max(max(len(f) for f in frames), len(cap))
    if h > MAX_H:
        return None
    top = (h - len(cap)) // 2
    side = pad(cap, top=top, bottom=h - len(cap) - top)
    out = []
    for f in frames:
        ft = (h - len(f)) // 2
        out.append(hcat(pad(f, w, top=ft, bottom=h - len(f) - ft), side))
    return out


def text_row(text: str) -> str:
    return TEXT_ROW + " ".join((text or "").split())[:60]


def captioned(frames: list[Grid], caption: str) -> list[Grid]:
    """Untertitel zu einer Figur. Die Figur bleibt IMMER im Bild (frueher: endete auf einem reinen
    Textbild -> ;skull GG sah aus, als wuerde der Totenkopf zu \"GG\").
    Reihenfolge: darunter -> darunter ohne leere Raender -> daneben -> als normale Chatzeile darunter."""
    text = (caption or "").strip()
    if not text:
        return frames
    cap = caption_grid(text)
    if cap:
        for fs in (frames, _trim_rows(frames)):
            for gap in (1, 0):
                if max(len(f) for f in fs) + gap + len(cap) <= MAX_H:
                    return [stack(f, cap, gap=gap) for f in fs]
        line = text_grid(text)
        for c in ([line] if width(line) else []) + [cap]:
            side = _beside(frames, c) or _beside(_trim_rows(frames), c)
            if side:
                return side
    fs = frames if max(len(f) for f in frames) < MAX_H else _trim_rows(frames)
    if max(len(f) for f in fs) >= MAX_H:
        fs = [f[len(f) - (MAX_H - 1):] if len(f) > MAX_H - 1 else f for f in fs]
    return [f + [text_row(text)] for f in fs]


# ── sprites ──────────────────────────────────────────────────────────────

SKULL = [
    "...#######...",
    ".###########.",
    "#############",
    "#############",
    "##...###...##",
    "##...###...##",
    "#############",
    ".#####.#####.",
    "..#########..",
    "..#.#.#.#.#..",
    "...#######...",
]

HEART_BIG = [
    ".##...##.",
    "####.####",
    "#########",
    "#########",
    ".#######.",
    "..#####..",
    "...###...",
    "....#....",
]

HEART_SMALL = [
    ".........",
    "..#...#..",
    ".###.###.",
    ".#######.",
    "..#####..",
    "...###...",
    "....#....",
    ".........",
]

CROWN = [
    "#.....#.....#",
    "##...###...##",
    "###.#####.###",
    "#############",
    "#++#++#++#++#",
    "#############",
]

FIRE = [
    "....#......",
    "....##.....",
    "...###..#..",
    "..####.##..",
    "..#######..",
    ".####+####.",
    ".###+++###.",
    ".##+++++##.",
    "..#++=++#..",
]

CAT = [
    "#...........#",
    "##.........##",
    "###.......###",
    "#############",
    "#############",
    "###..###..###",
    "###..###..###",
    "######.######",
    ".###########.",
    "..#########..",
]

CAT_BLINK = CAT[:5] + ["#############", "###++###++###"] + CAT[7:]

BUNNY = [
    ".##.....##.",
    ".##.....##.",
    ".##.....##.",
    ".###...###.",
    "..#######..",
    ".#########.",
    ".##.###.##.",
    ".####.####.",
    ".#########.",
    "..#######..",
]

BUNNY_FLOP = [
    "...........",
    "##.......##",
    ".##.....##.",
    ".###...###.",
] + BUNNY[4:]

GHOST = [
    "...#####...",
    ".#########.",
    "###########",
    "##..###..##",
    "##..###..##",
    "###########",
    "###########",
    "###########",
    "#.##.#.##.#",
]

FROG = [
    ".###.....###.",
    "#.#.#...#.#.#",
    ".###########.",
    "#############",
    "#############",
    "##.........##",
    ".###########.",
    "..##.....##..",
]

FROG_TONGUE = FROG[:5] + ["##...+++...##", ".####+++####.", "..##.+++.##.."]

KUNAI = [
    "...#....",
    "#++#####",
    "...#....",
]

STAR = [
    "....#....",
    "....#....",
    "...###...",
    "#########",
    ".#######.",
    "..#####..",
    "..##.##..",
    ".##...##.",
    "#.......#",
]

SPIKE = [
    "......#......",
    ".....###.....",
    "....##+##....",
    "...##+++##...",
    "..##+++++##..",
    "..#########..",
    "..##+#+#+##..",
    "..#########..",
]

DICE_PIPS = {
    1: [(4, 4)],
    2: [(2, 2), (6, 6)],
    3: [(2, 2), (4, 4), (6, 6)],
    4: [(2, 2), (2, 6), (6, 2), (6, 6)],
    5: [(2, 2), (2, 6), (4, 4), (6, 2), (6, 6)],
    6: [(2, 2), (4, 2), (6, 2), (2, 6), (4, 6), (6, 6)],
}


def dice_face(n: int) -> Grid:
    rows = [list(".#######.")] + [list("#########") for _ in range(7)] + [list(".#######.")]
    for y, x in DICE_PIPS[n]:
        rows[y][x] = "."
    return ["".join(r) for r in rows]


def coin_face(letter: str) -> Grid:
    body = [
        "...#####...",
        ".#########.",
        "###########",
        "###########",
        "###########",
        "###########",
        "###########",
        "###########",
        "###########",
        ".#########.",
        "...#####...",
    ]
    g = [list(r) for r in body]
    for y, row in enumerate(glyph_rows(letter)):
        for x, c in enumerate(row):
            if c == "#":
                g[3 + y][3 + x] = "+"
    return ["".join(r) for r in g]


def coin_edge(w: int) -> Grid:
    """Coin seen at an angle: same height, squeezed to `w` columns."""
    rows = []
    for y in range(11):
        cap = 1 if y in (0, 10) else 0
        inner = max(1, w - 2 * cap)
        rows.append(("." * cap + "#" * inner + "." * cap).center(11, "."))
    return rows


def crosshair(gap: int) -> Grid:
    size = 13
    c = size // 2
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            on_line = (x == c and abs(y - c) > gap) or (y == c and abs(x - c) > gap)
            dot = x == c and y == c
            row.append("#" if on_line else ("+" if dot else "."))
        rows.append("".join(row))
    return rows


# ── animations: each returns a list of grids (one per frame) ─────────────


def frames_skull(caption: str) -> list[Grid]:
    glow = [r.replace("...", "+++", 1) if i in (4, 5) else r for i, r in enumerate(SKULL)]
    eyes = [r.replace("...", "===") if i in (4, 5) else r for i, r in enumerate(SKULL)]
    seq = [SKULL, glow, eyes, glow, eyes]
    return captioned(seq, caption)


def frames_heart(caption: str) -> list[Grid]:
    seq = [HEART_SMALL, HEART_BIG, HEART_SMALL, HEART_BIG]
    return captioned(seq, caption)


def frames_crown(caption: str) -> list[Grid]:
    label = caption or "MVP"
    seq = []
    for gem in ("+", "=", ".", "="):
        seq.append([r.replace("+", gem) for r in CROWN])
    return captioned(seq, label)


def frames_fire(caption: str) -> list[Grid]:
    a = FIRE
    b = mirror(FIRE)
    c = ["." * 11] + FIRE[:-1]
    c[-1] = FIRE[-1]
    seq = [a, b, c, b, a]
    pair = [hcat(f, mirror(f)) for f in seq]
    return captioned(pair, caption)


def frames_cat(caption: str) -> list[Grid]:
    seq = [CAT, CAT, CAT_BLINK, CAT, CAT_BLINK]
    return captioned(seq, caption)


def frames_bunny(caption: str) -> list[Grid]:
    seq = [BUNNY, BUNNY_FLOP, BUNNY, BUNNY_FLOP]
    return captioned(seq, caption)


def frames_ghost(caption: str) -> list[Grid]:
    look_l = [r.replace("##..###..##", "#..###..###") for r in GHOST]
    look_r = [r.replace("##..###..##", "###..###..#") for r in GHOST]
    up = GHOST + ["." * 11]
    down = ["." * 11] + GHOST
    seq = [up, pad(look_l, bottom=1), down, pad(look_r, top=1), up]
    return captioned(seq, caption)


def frames_frog(caption: str) -> list[Grid]:
    seq = [FROG, FROG_TONGUE, FROG, FROG_TONGUE]
    return captioned(seq, caption)


def frames_jett(caption: str) -> list[Grid]:
    lane = MAX_W
    frames = []
    for x in (0, 6, 12, 18):
        knives = []
        for i, lag in enumerate((0, 3, 0)):
            k = shift(KUNAI, x - lag, lane)
            tail = x - lag - 1  # wind trail just behind the ring
            if tail >= 3:
                k[1] = k[1][: tail - 3] + "+.+" + k[1][tail:]
            knives.append(k)
        frames.append(stack(*knives, gap=1))
    return captioned(frames, caption)


BIG_STAR = [
    "......#......",
    "......#......",
    ".....###.....",
    ".....###.....",
    "#############",
    ".###########.",
    "...#######...",
    "...#######...",
    "..####.####..",
    "..###...###..",
    ".##.......##.",
]

SMALL_STAR = [
    "..#..",
    ".###.",
    "#####",
    ".###.",
    ".#.#.",
]


def frames_star(caption: str) -> list[Grid]:
    """A shooting star streaks in with a fading tail, lands big and twinkles."""
    w, h = MAX_W, len(BIG_STAR)
    bx = (w - width(BIG_STAR)) // 2
    frames: list[Grid] = []
    # the small star flies in from the top left, tail trailing up-left
    for sx, sy, tail in ((0, 0, 0), (5, 2, 6), (10, 4, 10)):
        canvas = [list("." * w) for _ in range(h)]
        for t in range(1, tail + 1):
            tx, ty = sx - t, sy + 2 - (t + 1) // 2
            _plot(canvas, tx, ty, "=" if t <= tail // 3 else "+")
        _paste(canvas, SMALL_STAR, sx, sy)
        frames.append(["".join(r) for r in canvas])
    # lands big with a burst
    left, right = bx - 3, bx + width(BIG_STAR) + 2
    burst = [list(r) for r in shift(BIG_STAR, bx, w)]
    for x, y in ((left, 1), (right, 1), (left - 1, 5), (right + 1, 5), (left + 1, 9), (right - 1, 9)):
        _plot(burst, x, y, "+")
    frames.append(["".join(r) for r in burst])
    # loop from here: two sparkles trade places
    for spots in (((left, 2), (right, 7)), ((right, 2), (left, 7))):
        tw = [list(r) for r in shift(BIG_STAR, bx, w)]
        for x, y in spots:
            _plot(tw, x, y, "#")
            for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                _plot(tw, nx, ny, "+")
        frames.append(["".join(r) for r in tw])
    return captioned(frames, caption)


def frames_spike(caption: str) -> list[Grid]:
    frames = []
    bar_w = 13
    for i, left in enumerate((13, 10, 7, 4, 1)):
        body = SPIKE if i % 2 == 0 else [r.replace("+", "=") for r in SPIKE]
        bar = "#" * left + "." * (bar_w - left)
        frames.append(stack(body, [bar], gap=1))
    # RankYoinker: lange Texte passten nicht (bis 143 Bloecke breit) -> wie die anderen Untertitel einpassen
    boom = fit_text(caption, allow_big=False) or caption_grid(caption) or text_grid("BOOM")
    burst = ["+" * width(boom)]
    for gap in (1, 0):
        last = stack(burst, boom, burst, gap=gap)
        if len(last) <= MAX_H:
            break
    else:
        last = boom
    frames.append(last)
    return frames


def frames_dice(_caption: str, rng: random.Random | None = None) -> tuple[list[Grid], int]:
    rng = rng or random.Random()
    result = rng.randint(1, 6)
    rolls = [rng.randint(1, 6) for _ in range(3)]
    frames = [dice_face(n) for n in rolls]
    frames.append(dice_face(result))
    return frames, result


def frames_coin(_caption: str, rng: random.Random | None = None) -> tuple[list[Grid], str]:
    rng = rng or random.Random()
    side = rng.choice("HT")
    other = "T" if side == "H" else "H"
    spin = [coin_face(other), coin_edge(7), coin_edge(3), coin_edge(7)]
    label = "HEADS" if side == "H" else "TAILS"
    return spin + [coin_face(side)], label


def frames_xhair(caption: str) -> list[Grid]:
    seq = [crosshair(g) for g in (1, 2, 4, 2, 1)]
    return captioned(seq, caption)


def frames_countdown(arg: str) -> list[Grid]:
    try:
        n = max(1, min(5, int(arg.strip() or "3")))
    except ValueError:
        n = 3
    frames = [scale2(text_grid(str(i))) for i in range(n, 0, -1)]
    frames.append(scale2(text_grid("GO")))
    return frames


def _plot(canvas: list[list[str]], x: int, y: int, c: str) -> None:
    if 0 <= y < len(canvas) and 0 <= x < len(canvas[0]) and canvas[y][x] == ".":
        canvas[y][x] = c


def _paste(canvas: list[list[str]], sprite: Grid, x: int, y: int) -> None:
    for dy, r in enumerate(sprite):
        for dx, c in enumerate(r):
            if c != "." and 0 <= y + dy < len(canvas) and 0 <= x + dx < len(canvas[0]):
                canvas[y + dy][x + dx] = c


def frames_big(text: str) -> list[Grid]:
    """Big callouts (GG, EZ, NT…): letters drop in one by one, then hop."""
    tokens = _normalize_tokens(text)[:4]
    big = fit_text(text) is not None and width(text_grid(text)) * 2 <= MAX_W
    letters = [scale2(glyph_rows(t)) if big else glyph_rows(t) for t in tokens]
    if not letters:
        return []
    gap = 2 if big else 1
    lh = len(letters[0])
    h = lh + 2  # spare rows: one above for the hop, one below for the bounce
    xs, x = [], 0
    for g in letters:
        xs.append(x)
        x += width(g) + gap
    w = x - gap

    def scene(ys: list[int | None]) -> Grid:
        canvas = [list("." * w) for _ in range(h)]
        for g, gx, gy in zip(letters, xs, ys):
            if gy is not None:
                _paste(canvas, g, gx, gy)
        return ["".join(r) for r in canvas]

    rest, hop = 1, 0
    # each letter falls (offscreen, low, bounce up, settle), staggered by one frame
    fall = [-lh + 2, rest + 1, rest]
    n = len(letters)
    frames = []
    for f in range(len(fall) + n - 1):
        ys = []
        for i in range(n):
            k = f - i
            ys.append(None if k < 0 else fall[min(k, len(fall) - 1)])
        frames.append(scene(ys))
    # loop from here: everyone hops and lands
    frames.append(scene([hop] * n))
    frames.append(scene([rest] * n))
    return frames


def frames_ace(caption: str) -> list[Grid]:
    word = text_grid(caption or "ACE")
    w = min(MAX_W, width(word) + 4)
    star_a = "".join("+" if i % 2 else "." for i in range(w))
    star_b = "".join("." if i % 2 else "+" for i in range(w))
    boxed = lambda border: [border] + pad(word, w, top=1, bottom=1) + [border]  # noqa: E731
    a, b = boxed(star_a), boxed(star_b)
    return [a, invert(a), b, invert(b), a]


def frames_wave(text: str) -> list[Grid]:
    g = fit_text(text, allow_big=False) or caption_grid(text)
    if g is None or len(g) + 2 > MAX_H:
        return []
    w, h = width(g), len(g) + 2
    frames = []
    for phase in range(5):
        canvas = [["." for _ in range(w)] for _ in range(h)]
        for x in range(w):
            dy = round(1 + math.sin(phase * 1.2 + x * 0.55))
            for y in range(len(g)):
                canvas[y + dy][x] = g[y][x]
        frames.append(["".join(r) for r in canvas])
    frames.append(pad(g, top=1, bottom=1))
    return frames


def frames_matrix(caption: str, rng: random.Random | None = None) -> list[Grid]:
    rng = rng or random.Random()
    w, h = MAX_W - 2, 8
    drops = [(rng.randrange(w), rng.randrange(-h, h)) for _ in range(14)]
    frames = []
    for t in range(5):
        canvas = [["." for _ in range(w)] for _ in range(h)]
        for x, y0 in drops:
            head = y0 + t * 2
            for k, c in enumerate("#=+"):
                y = head - k
                if 0 <= y < h:
                    canvas[y][x] = c
        frames.append(["".join(r) for r in canvas])
    cap = caption_grid(caption)
    if cap:
        k = max(0, min(2, (MAX_H - len(cap)) // 2))
        frames.append(stack(frames[-1][:k], cap, frames[-1][h - k:], gap=0) if k else cap)
    return frames


def frames_flip(text: str) -> list[Grid]:
    g = fit_text(text, allow_big=False) or caption_grid(text) or text_grid("?")
    framed = pad(g, top=1, bottom=1)
    framed = ["." + r + "." for r in framed]
    return [framed, invert(framed), framed, invert(framed)]


def frames_banner(text: str) -> list[Grid] | None:
    """Static banner that fits in one bubble: one line, or two stacked lines."""
    g = fit_text(text, allow_big=False)
    if g is not None:
        return [pad(g, top=1, bottom=1)]
    cap = caption_grid(text)
    if cap is not None:
        return [pad(cap, top=1, bottom=1)]
    return None


# ── more sprites ─────────────────────────────────────────────────────────


def vshift(grid: Grid, dy: int, h: int) -> Grid:
    """Place `grid` dy rows down inside a canvas `h` rows tall (clips top/bottom)."""
    w = width(grid)
    out = ["." * w for _ in range(h)]
    for i, r in enumerate(grid):
        y = dy + i
        if 0 <= y < h:
            out[y] = r
    return out


ROCKET = [
    "....#....",
    "...###...",
    "...#+#...",
    "...###...",
    "..#####..",
    "..#####..",
    "..#####..",
    ".#######.",
    "##.###.##",
    "#..#.#..#",
]
FLAME_SMALL = ["...+=+...", "....+...."]
FLAME_BIG = ["..+===+..", "...+=+..."]

TROPHY = [
    "#############",
    "#.#########.#",
    "#.#########.#",
    ".#.#######.#.",
    "...#######...",
    "....#####....",
    ".....###.....",
    ".....###.....",
    "...#######...",
    "...#######...",
]

THUMBS = [
    "....##.....",
    "...###.....",
    "...###.....",
    "..########.",
    "##.#######.",
    "##.########",
    "##.#######.",
    "##.########",
    "##.#######.",
]

SMILE = [
    "...#####...",
    ".#########.",
    "###########",
    "###.###.###",
    "###.###.###",
    "###########",
    "##.#####.##",
    "###.....###",
    ".#########.",
    "...#####...",
]
SMILE_WINK = SMILE[:3] + ["#######.###", "##...##.###"] + SMILE[5:]

BOLT = [
    ".....##..",
    "....##...",
    "...##....",
    "..######.",
    ".....##..",
    "....##...",
    "...##....",
    "..##.....",
    ".##......",
    "#........",
]

TOMB = [
    "....#####....",
    "..#########..",
    ".###########.",
    ".#####.#####.",
    ".###.....###.",
    ".#####.#####.",
    ".#####.#####.",
    ".###########.",
    ".###########.",
    "#############",
]


def eye_pair(px: int, blink: bool = False) -> Grid:
    if blink:
        one = [".........", ".........", ".........", "#########", ".........", "........."]
    else:
        one = [".#######.", "#########"]
        mid = list("#########")
        mid[px] = mid[px + 1] = "."
        one += ["".join(mid)] * 2 + ["#########", ".#######."]
    return hcat(one, one, gap=3)


def radar(angle_deg: float, blip: bool) -> Grid:
    size, c = 13, 6
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            dx, dy = x - c, y - c
            r = math.hypot(dx, dy)
            ch = "."
            if 5.5 <= r <= 6.5:
                ch = "#"
            elif r < 5.5:
                a = math.degrees(math.atan2(dy, dx)) % 360
                diff = (angle_deg - a) % 360
                if diff < 12:
                    ch = "#"
                elif diff < 45:
                    ch = "+"
            if (x, y) == (c, c):
                ch = "#"
            if blip and (x, y) in ((9, 3), (10, 3), (9, 4), (10, 4)):
                ch = "="
            row.append(ch)
        rows.append("".join(row))
    return rows


def frames_rocket(caption: str) -> list[Grid]:
    h = MAX_H if not caption else 12
    ship_s, ship_b = ROCKET + FLAME_SMALL, ROCKET + FLAME_BIG
    seq = [vshift(ship_s, 1, h), vshift(ship_b, 1, h), vshift(ship_b, -2, h),
           vshift(ship_b, -6, h), vshift(ship_b, -11, h)]
    return captioned(seq, caption or "GO")


def frames_trophy(caption: str) -> list[Grid]:
    seq = []
    for x in (-2, 2, 6, 10, 14):
        g = [list(r) for r in TROPHY]
        for y in range(1, 5):  # diagonal shine across the cup
            for k in (0, 1):
                xx = x + k + y
                if 0 <= xx < len(g[y]) and g[y][xx] == "#":
                    g[y][xx] = "+"
        seq.append(["".join(r) for r in g])
    return captioned(seq, caption or "GG")


def frames_thumbs(caption: str) -> list[Grid]:
    h = len(THUMBS) + 1
    seq = [vshift(THUMBS, 1, h), vshift(THUMBS, 0, h), vshift(THUMBS, 1, h), vshift(THUMBS, 0, h)]
    return captioned(seq, caption)


def frames_smile(caption: str) -> list[Grid]:
    return captioned([SMILE, SMILE_WINK, SMILE, SMILE_WINK, SMILE], caption)


def frames_eyes(caption: str) -> list[Grid]:
    return captioned([eye_pair(3), eye_pair(1), eye_pair(5), eye_pair(3, blink=True), eye_pair(3)], caption)


def frames_bolt(caption: str) -> list[Grid]:
    sky = pad(BOLT, 15, top=1, bottom=1)
    dark = ["." * 15 for _ in sky]
    return captioned([dark, sky, invert(sky), sky, invert(sky), sky], caption)


def frames_rip(caption: str) -> list[Grid]:
    h = len(TOMB)
    rise = [vshift(TOMB, d, h) for d in (8, 5, 2, 0)]
    return captioned(rise, caption or "RIP")


def frames_radar(caption: str) -> list[Grid]:
    seq = [radar(a, blip=a >= 300 or a < 60) for a in (90, 180, 270, 330, 20)]
    return captioned(seq, caption)


def frames_hp(caption: str) -> list[Grid]:
    frames = []
    bar_w = 22
    for hp in (100, 75, 40, 15, 1):
        fill = max(1, round(bar_w * hp / 100))
        inner = ("#" if hp > 30 else "=") * fill + "." * (bar_w - fill)
        bar = ["#" * (bar_w + 2), "#" + inner + "#", "#" + inner + "#", "#" * (bar_w + 2)]
        frames.append(stack(text_grid(str(hp)), bar))
    return captioned(frames, caption)


def frames_clutch(arg: str) -> list[Grid]:
    try:
        n = max(1, min(5, int(arg.strip() or "5")))
    except ValueError:
        n = 5
    g = pad(text_grid(f"1V{n}"), top=1, bottom=1)
    return [g, invert(g), g, invert(g), g]


def frames_marquee(text: str, *, step: int = 3, loops: int = 2) -> list[Grid]:
    """Right-to-left LED scroll in a 26-wide window.

    Each loop but the last scrolls the text fully across. The last loop
    settles: short text stops centred, long text stops on its tail and then
    shows the two-line stacked version so the whole message is readable.
    """
    g = text_grid(text)
    if not g:
        return []
    tw, w = width(g), MAX_W
    finale = frames_banner(text) if tw > w else None
    # long text stops on its tail, starting at a letter edge (glyphs are 5 + 1 gap)
    end = (w - tw) // 2 if tw <= w else -(-(tw - w) // 6) * -6
    xs: list[int] = []
    for _ in range(max(1, loops) - 1):
        xs += list(range(w - step, -tw, -step))
    xs += list(range(w - step, end, -step)) + [end]
    frames = [pad(shift(g, x, w), top=1, bottom=1) for x in xs]
    if finale:
        # Valorant won't redraw an open chat bubble whose height changes on
        # edit, so every frame gets the finale's height.
        h = len(finale[0])
        top = (h - len(frames[0])) // 2
        frames = [["." * w] * top + f + ["." * w] * (h - len(f) - top) for f in frames]
        frames += [pad(finale[0], w) if width(finale[0]) < w else finale[0]]
    return frames


# ═════════════════════════════ RankYoinker: eigene Animationen ═════════════════════════════

RY_LOGO = [
    "####...#...#",
    "#...#...#.#.",
    "####.....#..",
    "#..#.....#..",
    "#...#....#..",
]


RY_KUNAI = [
    "....#.........",
    ".##.#######...",
    "#..##########=",
    ".##.#######...",
    "....#.........",
]


def frames_ry(caption: str) -> list[Grid]:
    """Grosser Kunai fliegt durch und zieht das RY hinter sich auf, Einschlag mit Funken; die Schleife:
    breiter Lichtstrahl ueber das ganze Bild, dazu blitzen Funken und das Logo pulsiert."""
    w = MAX_W
    logo = pad(scale2(RY_LOGO), w, top=1, bottom=1)
    h = len(logo)
    kw = width(RY_KUNAI)
    frames: list[Grid] = []
    for x in (-6, 1, 8, 15, 22):
        g = [["."] * w for _ in range(h)]
        for y in range(h):                       # Logo entsteht hinter dem Kunai: frisch = blass, dann voll
            for cx in range(min(w, max(0, x))):
                if logo[y][cx] == "#":
                    age = x - cx
                    g[y][cx] = "+" if age <= 2 else "=" if age <= 5 else "#"
        ky = (h - len(RY_KUNAI)) // 2
        for dy, row in enumerate(RY_KUNAI):
            for dx in range(-1, kw + 1):         # dunkler Rand, damit sich der Kunai von den Buchstaben abhebt
                if 0 <= x + dx < w:
                    g[ky + dy][x + dx] = row[dx] if 0 <= dx < kw else "."
        for dy, n in ((0, 5), (2, 8), (4, 5)):   # Fahrtwind
            for cx in range(x - n, x - 1):
                if 0 <= cx < w and g[ky + dy][cx] == "." and (cx + dy) % 2:
                    g[ky + dy][cx] = "+"
        frames.append(["".join(r) for r in g])
    glow = [r.replace("#", "=") for r in logo]
    sparks = (((11, 1), (13, 9), (17, 6)), ((12, 4), (23, 8), (15, 10)), ((13, 0), (24, 5), (16, 8)),
              ((11, 11), (19, 1), (22, 10)), ((12, 2), (17, 9), (24, 11)))

    def lit(base: Grid, pts, beam=None) -> Grid:
        g = [list(r) for r in base]
        for y in range(h):
            if beam is None:
                break
            for x in range(w):
                d = x - (beam - y // 2)
                if 0 <= d <= 4:
                    g[y][x] = {"#": "=+.+="[d], ".": "." if d in (0, 4) else "+"}.get(g[y][x], g[y][x])
        for x, y in pts:
            for dx, dy, c in ((0, 0, "#"), (-1, 0, "+"), (1, 0, "+"), (0, -1, "+"), (0, 1, "+")):
                if 0 <= x + dx < w and 0 <= y + dy < h and base[y + dy][x + dx] == ".":
                    g[y + dy][x + dx] = c
        return ["".join(r) for r in g]

    frames += [invert(logo), lit(logo, sparks[0] + sparks[1])]
    # Schleife ab hier (loop_from=7)
    for i, bx in enumerate((1, 8, 15, 22)):
        frames.append(lit(logo, sparks[i + 1], bx))
    frames += [glow, lit(logo, sparks[0])]
    return captioned(frames, caption)


def frames_defuse(caption: str) -> list[Grid]:
    """Spike wird entschaerft: Balken laeuft voll, dann DEFUSED (oder eigener Text)."""
    frames: list[Grid] = []
    bar_w = 13
    for i, full in enumerate((0, 3, 6, 9, 13)):
        body = SPIKE if i % 2 == 0 else [r.replace("+", "=") for r in SPIKE]
        bar = "=" * full + "." * (bar_w - full)
        frames.append(stack(body, [bar], gap=1))
    word = fit_text(caption or "GG", allow_big=False)
    done = [r.replace("+", ".") for r in SPIKE]
    if word is not None:
        frames.append(stack(done, word, gap=0))           # 8 + 5 = 13 Zeilen (vorher 14: oberste abgeschnitten)
    else:                                                  # langer eigener Text: zweizeilig statt still "GG"
        cap = caption_grid(caption)
        frames.append(pad(cap, top=1, bottom=1) if cap else stack(done, text_grid("GG"), gap=0))
    return frames


def _orb(on: bool) -> Grid:
    return [".#.", "###", ".#."] if on else [".+.", "+.+", ".+."]


def frames_ult(arg: str) -> list[Grid]:
    """Ult-Punkte fuellen sich (;ult 7 = 7 Punkte), dann blinkt ULT."""
    try:
        n = max(2, min(6, int((arg or "").strip() or "6")))
    except ValueError:
        n = 6
    frames: list[Grid] = []
    for filled in range(0, n + 1):
        row: Grid = []
        for i in range(n):
            row = _orb(i < filled) if not row else hcat(row, _orb(i < filled), gap=1)
        frames.append(pad(row, MAX_W, top=1, bottom=1))
    word = text_grid("ULT")
    ready = pad(scale2(word) if width(word) * 2 <= MAX_W else word, MAX_W, top=0, bottom=0)
    return frames + [ready, invert(ready), ready]


def _scope(r: float) -> Grid:
    size = 13
    c = size // 2
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            d = math.hypot(x - c, y - c)
            if abs(d - r) < 0.55:
                row.append("#")
            elif (x == c or y == c) and d < r - 1.2 and d > 1.2:
                row.append("+")
            elif x == c and y == c:
                row.append("=")
            else:
                row.append(".")
        rows.append("".join(row))
    return rows


def frames_op(caption: str) -> list[Grid]:
    """Operator-Zielfernrohr zoomt rein, Treffer-Blitz, dann ONE TAP (oder eigener Text)."""
    seq = [_scope(r) for r in (6.0, 5.2, 4.4, 5.0)]
    hit = invert(seq[-1])
    word = fit_text(caption or "OP", allow_big=False) or caption_grid(caption) or text_grid("OP")
    return seq + [hit, pad(word, MAX_W, top=1, bottom=1)]


# ═════════════════════════════ Abspiel-Logik (effects.py, ohne asyncio) ═════════════════════════════

_HANGUL_FILLER = "\u3164"
_NBSP = "\u00a0"


def _char_units(ch: str) -> float:
    """Ungefaehre Breite von ch in Hangul-Filler-Einheiten (U+3164) in VALORANTs Schrift."""
    if ch in "█░▒▓":
        return 1.05
    if ch in ".,'`!|iIl1:; ":
        return 0.22
    if ch in "()[]{}/\\-_~^*+<>":
        return 0.34
    if ch in "mwMW@":
        return 0.62
    if ch == _NBSP:
        return 0.24
    return 0.44


def pack_single_bubble(rows: list[str], *, line_units: float = 29.8, lead_units: int = 25) -> str:
    """Mehrere Zeilen in EINE Nachricht: jede Zeile mit Hangul-Fillern bis knapp unter die Zeilenbreite."""
    parts: list[str] = [_HANGUL_FILLER * lead_units]
    for i, raw in enumerate(rows):
        row = raw.replace(" ", _NBSP)
        units = sum(_char_units(ch) for ch in row)
        if i + 1 < len(rows):
            pad_n = max(1, int(line_units - units))
            parts.append(row + (_HANGUL_FILLER * pad_n))
        else:
            parts.append(row)
    return " ".join(parts)


_BLOCKS = set("█▓▒░")
BUBBLE_WIDTH = 26


def pack_block_rows(rows: list[str], width_: int = BUBBLE_WIDTH) -> str:
    """Blockzeilen in EINE Nachricht: jede Zeile mittig auf genau 26 Bloecke, getrennt durch Leerzeichen.
    Zwei Zeilen passen nicht in eine Chatzeile -> jede bricht in eine eigene Zeile um."""
    out = []
    for r in rows:
        r = r[:width_]
        left = (width_ - len(r)) // 2
        out.append("░" * left + r + "░" * (width_ - len(r) - left))
    return " ".join(out)


def pack_rows(rows: list[str]) -> str:
    if rows and all(set(r) <= _BLOCKS for r in rows):
        return pack_block_rows(rows)
    if len(rows) > 1 and all(set(r) <= _BLOCKS for r in rows[:-1]):
        # Bild + Untertitel als Chatschrift: das erste "Wort" der Textzeile beginnt mit Hangul-Fillern
        # (breiter als der Rest der Zeile nach 26 Bloecken) -> bricht sicher in eine eigene Zeile um, mittig.
        text = rows[-1].strip().replace(" ", _NBSP)
        units = sum(_char_units(ch) for ch in text)
        lead = max(3, int((BUBBLE_WIDTH * 1.05 - units) / 2))
        return pack_block_rows(rows[:-1]) + " " + _HANGUL_FILLER * lead + text
    return pack_single_bubble(rows)


def nudge(payload: str) -> str:
    """Eine Ecke umdrehen (░<->▒): ein offenes Chatfenster zeichnet eine Aenderung erst,
    wenn danach noch eine ANDERE kommt -> nach dem letzten Bild eine fast gleiche Kopie."""
    if payload[:1] == "░":
        return "▒" + payload[1:]
    if payload[:1] == "▒":
        return "░" + payload[1:]
    return payload + " "


def settle(out: list, last: str) -> None:
    """Abschluss: letztes Bild + Kopie, kurz darauf beides noch einmal. Kommt ein aelteres Bild verspaetet an,
    bliebe die Nachricht sonst darauf stehen ("love you jett" endete auf "ve you")."""
    out[-1] = (last, min(out[-1][1], 0.4))
    out += [(nudge(last), SETTLE), (last, 0.4), (nudge(last), 0.0)]


SETTLE = 1.2
BANNER_SPEEDS = {"slow": (2, 0.6), "normal": (3, 0.5), "fast": (4, 0.4)}
SPEED_FACTOR = {"slow": 1.25, "normal": 1.0, "fast": 0.8}
MAX_EDITS = 40
BANNER_MAX_EDITS = 16
ONCE = 10_000          # loop_from fuer Animationen mit Geschichte: nie wiederholen


def _looped(frames: list, loops: int, start: int = 0) -> list:
    """frames[start:] wiederholen, ohne das Intro zu wiederholen; nie ueber MAX_EDITS."""
    head, body = frames[:start], frames[start:]
    if not body:
        return frames
    n = max(1, min(int(loops), (MAX_EDITS - len(head)) // len(body)))
    return head + body * n


def _build_sparkle_frames(text: str) -> list[str]:
    label = text.strip() or "cute"
    return [f". * + {label} + * .", f"* + ~ {label} ~ + *", f"+ ~ * {label} * ~ +",
            f"~ * + {label} + * ~", f"* + ~ {label} ~ + *"]


def _build_dance_frames(caption: str = "") -> list[str]:
    tail = f" {caption}" if caption else ""
    return [f"~ <(^-^)> ~{tail}", f"* \\(^-^)/ *{tail}", f"~ /(^-^)\\ ~{tail}",
            f"* <(^o^)> *{tail}", f"~ \\(^w^)/ ~{tail}", f"* <(^-^)> <3{tail}"]


def _build_loading_frames(text: str) -> list[str]:
    label = text.strip() or "carrying"
    frames = []
    for filled, pct in ((2, "20%"), (4, "40%"), (6, "60%"), (8, "80%"), (10, "100%")):
        frames.append(f"[{'█' * filled}{'░' * (10 - filled)}] {pct} {label}")
    frames.append(f"* [██████████] {label} ready! <3 *")
    return frames


def _build_typewriter_frames(text: str) -> list[str]:
    label = text.strip() or "hello <3"
    frames: list[str] = []
    step = max(1, len(label) // 8)
    for i in range(step, len(label) + 1, step):
        frames.append(f"> {label[:i]}_")
    if not frames or not frames[-1].startswith(f"> {label}"):
        frames.append(f"> {label}_")
    frames.append(f"* {label} *")
    return frames


_8BALL = ("it is certain", "without a doubt", "yes, definitely", "ask again after the round",
          "signs point to yes", "outlook not so good", "my sources say no", "very doubtful",
          "concentrate and ask again", "yes - if you stop dry peeking")

# Texte, die der Dienst liefert (;rank, ;session): name -> fn(arg) -> str oder None
PROVIDERS: dict[str, Callable[[str], str | None]] = {}


class Command:
    """Ein Chat-Befehl (bewusst keine dataclass: der Dienst laedt das Modul per Dateipfad,
    dataclasses + __future__.annotations brauchen dafuer einen Eintrag in sys.modules)."""
    __slots__ = ("name", "help", "build", "line", "text", "aliases", "delay", "sample_arg", "group", "loop_from")

    def __init__(self, name, help, build=None, *, line=None, text=None, aliases=(), delay=0.6,
                 sample_arg="", group="art", loop_from=0):
        self.name, self.help, self.build, self.line, self.text = name, help, build, line, text
        self.aliases, self.delay, self.sample_arg, self.group, self.loop_from = aliases, delay, sample_arg, group, loop_from


def _first(frames_and_result):
    return frames_and_result[0]


def _provided(name):
    def run(a, r):
        fn = PROVIDERS.get(name)
        return fn(a) if fn else None
    return run


# ═════════════════════════════ Mini-Emotes (mini.py, eine Chatzeile) ═════════════════════════════
# Nur einfaches ASCII: die Chat-Schrift ist proportional und kennt viele Zeichen nicht. Kein Bild haengt an
# fuehrenden oder doppelten Leerzeichen, die kuerzt der Chat womoeglich.

EMOTES: dict[str, list[str]] = {
    "hi": ["(^-^)/", "(^-^)-", "(^o^)/", "(^-^)- hi!", "(^o^)/ hi!"],
    "hug": [
        "(>^-^)> . . . . <(^-^<)",
        "(>^-^)> . . <(^-^<)",
        "(>^-^)><(^-^<)",
        "(>^w^)><(^w^<) <3",
        "* (>^w^)><(^w^<) <3 *",
    ],
    "kiss": ["(^-^)", "(^3^)", "(^3^) ~<3", "(^3^) ~ ~<3", "(^3^) ~ ~ ~<3", "(^w^) * <3 *"],
    "hearts": ["<3 . . . .", "<3 <3 . . .", "<3 <3 <3 . .", "<3 <3 <3 <3 .", "<3 <3 <3 <3 <3", "* <3 <3 <3 <3 <3 *"],
    "nya": ["=^.^= ~", "=^-^= ~~", "=^o^= ~ nya", "=^.^= ~~ nya~", "=^w^= ~ nya~ <3"],
    "party": ["* \\(^o^)/ .", ". <(^o^)> *", "+ \\(^w^)/ +", "* ~(^o^)~ .", ". \\(^o^)/ * woo!", "* \\(^w^)/ * woo!"],
    "shrug": ["(o_o)", "-(o_o)-", "-\\_(o_o)_/-", "-\\_(-_-)_/-", "-\\_(o_o)_/- idk"],
    "cry": ["(._.)", "(;_;)", "(T_T) .", "(T_T) . .", "(ToT) . . .", "(T_T) . . ."],
    "rage": ["(-_-)", "(-_-)#", "(>_<)#", "#(>o<)#", "##(>O<)## !!", "#(>o<)# !!!"],
    "sleep": ["(-_-)", "(-_-) z", "(-o-) zZ", "(-_-) zZz", "(-o-) zZzZ", "(-_-) zZzZz"],
    "pew": [
        "(-_-)=> . . . . (o_o)",
        "(-_-)=> - . . . (o_o)",
        "(-_-)=> . . - . (O_O)",
        "(-_-)=> . . . - (O_O)",
        "(-_-)=> . . . . *(x_x)*",
        "(^_^)=> . . . . (x_x) rip",
    ],
    "table": [
        "(o_o) |__|",
        "(-_-) |__|",
        "(>_<)/ |__|",
        "(>o<)/ ~ |--|",
        "(>O<)/ ~ ~ |--| !!",
        "(^_^) . . . |--|",
    ],
    "fish": [
        "><(((\"> ~ ~ ~ ~ ~",
        "~ ><(((\"> ~ ~ ~ ~",
        "~ ~ ><(((\"> ~ o ~",
        "~ ~ ~ ><(((\"> o ~",
        "~ ~ ~ ~ ><(((\"> ~",
        "~ ~ ~ ~ ~ ><(((\">",
    ],
    "rose": ["--", "-->--", "}-->--", "o}-->--", "@}-->--", "* @}-->-- *", "@}-->-- <3"],
    "mouse": [
        "=^..^= . . . . <:3 )~~",
        "=^..^= . . . <:3 )~~~",
        "=^o.o^= . . <:3 )~~",
        "=^o.o^= . <:3 )~~~ !",
        "=^o.o^= . . . <:3 )~~ !!",
        "=^-.-^= . . . . . <:3 )~~~",
    ],
    "shark": [
        "~\\o/~~~~~~/\\~",
        "~\\o/~~~~/\\~~~",
        "~\\o/~~/\\~~~~~",
        "~\\o/~/\\~~~~~~ !!",
        "~~/\\~~~~~~~~~",
        "~~~~~/\\~~~~~~ burp",
    ],
    "crab": ["(V)(o,,o)(V)", "(v)(o,,o)(V)", "(V)(o,,o)(v)", "(V)(^,,^)(V)", "(v)(^,,^)(v)"],
    "worm": ["_____0>", "_/\\___0>", "__/\\__0>", "___/\\_0>", "_/\\_/\\_0>"],
    "spider": ["/\\(oo)/\\", "//(oo)\\\\", "/\\(OO)/\\", "//(OO)\\\\", "/\\(oo)/\\ boo"],
    "monkey": ["@('_')@", "@(o_o)@", "@(-_-)@", "@(^o^)@ ooh", "@(^O^)@ ooh aah"],
    "pig": ["^(*(oo)*)^", "^(-(oo)-)^", "^(*(oo)*)^ oink", "^(^(oo)^)^ oink oink"],
    "robot": ["d[ o_o ]b", "d[ o_O ]b beep", "d[ O_o ]b boop", "d[ -_- ]b beep", "d[ ^_^ ]b boop"],
    "vibe": ["d(-_-)b", "~ d(-_-)b", "d(-_-)b ~", "~ d(^_^)b ~", "~~ d(^o^)b ~~"],
    "rock": ["\\m/(-_-)\\m/", "\\m/(>_<)\\m/", "* \\m/(>o<)\\m/ *", "\\m/(>_<)\\m/", "* \\m/(^o^)\\m/ *"],
    "punch": [
        "(Q'-') . . . . (o_o)",
        "(Q'-')=O . . . (o_o)",
        "(Q'-')===O . . (O_O)",
        "(Q'-')======O*(>_<)",
        "(Q'-') . . . . *(x_x)*",
        "\\(^-^)/ . . . . (x_x) KO",
    ],
    "sword": [
        "o==[]",
        "o==[]::::",
        "o==[]::::::::",
        "o==[]::::::::::::>",
        "o==[]::::::::::::> *",
        "* o==[]::::::::::::> *",
    ],
    "coffee": ["c[_]", "c[_] ~", "c[_] ~ ~", "(-_-)c[_] ~", "(^_^)c[_] ~ ahh"],
}


def _mini(name: str) -> Callable[[str], list[str]]:
    def build(caption: str) -> list[str]:
        tail = f" {caption.strip()[:40]}" if caption.strip() else ""
        return [f + tail for f in EMOTES[name]]

    return build


COMMANDS: list[Command] = [
    # RankYoinker
    Command("ry", "RankYoinker logo with a kunai", lambda a, r: frames_ry(a), aliases=("rankyoinker", "yoink"), delay=0.45, group="ry", loop_from=7),
    Command("defuse", "spike defuse bar (;defuse NT)", lambda a, r: frames_defuse(a.upper()), aliases=("def",), delay=0.7, group="ry", loop_from=ONCE),
    Command("ult", "ult points filling up (;ult 7)", lambda a, r: frames_ult(a), aliases=("ulti",), delay=0.5, group="ry", loop_from=ONCE),
    Command("op", "Operator scope, one tap", lambda a, r: frames_op(a.upper()), aliases=("operator", "awp"), delay=0.55, group="ry", loop_from=ONCE),
    Command("rank", "your current rank (from RankYoinker)", text=_provided("rank"), group="ry"),
    Command("session", "today's session: wins, losses, RR", text=_provided("session"), group="ry"),
    # grosse Callouts
    Command("gg", "big GG", lambda a, r: frames_big("GG"), aliases=("ggs",), group="callouts", loop_from=-2),
    Command("ez", "big EZ", lambda a, r: frames_big("EZ"), group="callouts", loop_from=-2),
    Command("nt", "big NT", lambda a, r: frames_big("NT"), group="callouts", loop_from=-2),
    Command("wp", "big WP", lambda a, r: frames_big("WP"), group="callouts", loop_from=-2),
    Command("ty", "big TY", lambda a, r: frames_big("TY"), group="callouts", loop_from=-2),
    Command("ace", "flashing ACE (or ;ace TEXT)", lambda a, r: frames_ace(a.upper()[:4]), group="callouts"),
    Command("count", "3-2-1-GO countdown (;count 5)", lambda a, r: frames_countdown(a), delay=1.0, aliases=("countdown",), group="callouts", loop_from=ONCE),
    Command("wave", "text riding a wave", lambda a, r: frames_wave(a or "GLHF"), sample_arg="GLHF", group="callouts"),
    Command("flip", "flashing inverted text", lambda a, r: frames_flip(a or "GG"), aliases=("invert",), sample_arg="EZ", group="callouts"),
    # Figuren
    Command("skull", "skull with glowing eyes", lambda a, r: frames_skull(a), aliases=("dead",), group="art"),
    Command("heart", "beating heart", lambda a, r: frames_heart(a), aliases=("love",), sample_arg="TY", group="art"),
    Command("crown", "crown + MVP", lambda a, r: frames_crown(a.upper()), aliases=("mvp", "king"), group="art"),
    Command("fire", "flames", lambda a, r: frames_fire(a), aliases=("lit", "onfire"), group="art"),
    Command("cat", "blinking cat", lambda a, r: frames_cat(a), aliases=("kitty", "meow"), group="art"),
    Command("bunny", "bunny with flopping ears", lambda a, r: frames_bunny(a), aliases=("bun",), group="art"),
    Command("ghost", "floating ghost", lambda a, r: frames_ghost(a), aliases=("boo",), group="art"),
    Command("frog", "frog catching a fly", lambda a, r: frames_frog(a), aliases=("ribbit",), group="art"),
    Command("jett", "kunai volley", lambda a, r: frames_jett(a), aliases=("knives", "kunai"), group="art"),
    Command("star", "shooting star", lambda a, r: frames_star(a), aliases=("wish",), group="art", loop_from=4),
    Command("spike", "spike timer that blows up", lambda a, r: frames_spike(a.upper()), aliases=("bomb",), delay=0.8, group="art", loop_from=ONCE),
    Command("xhair", "crosshair bloom", lambda a, r: frames_xhair(a), aliases=("crosshair", "aim"), group="art"),
    Command("matrix", "falling code rain", lambda a, r: frames_matrix(a, r), aliases=("rain",), group="art"),
    Command("rocket", "rocket launch", lambda a, r: frames_rocket(a.upper()), aliases=("launch",), group="art", loop_from=ONCE),
    Command("trophy", "shining trophy", lambda a, r: frames_trophy(a.upper()), aliases=("win",), group="art", loop_from=ONCE),
    Command("thumbs", "bouncing thumbs up", lambda a, r: frames_thumbs(a), aliases=("like", "nice"), group="art"),
    Command("smile", "winking smiley", lambda a, r: frames_smile(a), aliases=("wink",), group="art"),
    Command("eyes", "eyes looking around", lambda a, r: frames_eyes(a), aliases=("look", "sus"), group="art"),
    Command("bolt", "lightning strike", lambda a, r: frames_bolt(a), aliases=("zap",), group="art"),
    Command("rip", "tombstone rises", lambda a, r: frames_rip(a.upper()), aliases=("grave",), group="art", loop_from=ONCE),
    Command("radar", "radar sweep", lambda a, r: frames_radar(a), aliases=("scan",), group="art"),
    Command("hp", "health bar draining", lambda a, r: frames_hp(a), aliases=("health",), delay=0.7, group="art", loop_from=ONCE),
    Command("clutch", "flashing 1vN (;clutch 3)", lambda a, r: frames_clutch(a), sample_arg="4", group="art"),
    # Mini-Emotes
    Command("hi", "waves hello", line=_mini("hi"), aliases=("hello",), group="mini", loop_from=1),
    Command("hug", "two friends hugging", line=_mini("hug"), group="mini", loop_from=3),
    Command("kiss", "blows a kiss", line=_mini("kiss"), aliases=("mwah",), group="mini", loop_from=ONCE),
    Command("hearts", "row of hearts", line=_mini("hearts"), group="mini"),
    Command("nya", "tiny cat", line=_mini("nya"), aliases=("neko",), group="mini"),
    Command("dance", "dancing emoticon", line=_build_dance_frames, group="mini"),
    Command("party", "celebrating", line=_mini("party"), aliases=("yay",), group="mini"),
    Command("shrug", "shrugs", line=_mini("shrug"), aliases=("idk",), group="mini", loop_from=2),
    Command("cry", "crying", line=_mini("cry"), aliases=("sad",), group="mini", loop_from=2),
    Command("rage", "getting angrier", line=_mini("rage"), aliases=("mad",), group="mini", loop_from=2),
    Command("sleep", "falls asleep", line=_mini("sleep"), aliases=("zzz", "afk"), group="mini", loop_from=1),
    Command("pew", "shoots someone", line=_mini("pew"), aliases=("shoot",), group="mini", loop_from=ONCE),
    Command("table", "flips a table", line=_mini("table"), aliases=("tableflip",), group="mini", loop_from=ONCE),
    Command("fish", "swimming fish", line=_mini("fish"), group="mini"),
    Command("rose", "growing rose", line=_mini("rose"), aliases=("flower",), group="mini", loop_from=ONCE),
    Command("mouse", "mouse escaping a cat", line=_mini("mouse"), group="mini", loop_from=ONCE),
    Command("shark", "shark attack", line=_mini("shark"), group="mini", loop_from=ONCE),
    Command("crab", "snapping crab", line=_mini("crab"), group="mini"),
    Command("worm", "inching worm", line=_mini("worm"), group="mini"),
    Command("spider", "creepy spider", line=_mini("spider"), group="mini"),
    Command("monkey", "cheeky monkey", line=_mini("monkey"), aliases=("ape",), group="mini"),
    Command("pig", "oinking pig", line=_mini("pig"), aliases=("oink",), group="mini"),
    Command("robot", "beeping robot", line=_mini("robot"), aliases=("beep",), group="mini"),
    Command("vibe", "listening to music", line=_mini("vibe"), aliases=("music",), group="mini"),
    Command("rock", "rock on", line=_mini("rock"), aliases=("metal",), group="mini"),
    Command("punch", "knocks someone out", line=_mini("punch"), aliases=("ko",), group="mini", loop_from=ONCE),
    Command("sword", "draws a sword", line=_mini("sword"), aliases=("blade",), group="mini", loop_from=ONCE),
    Command("coffee", "coffee break", line=_mini("coffee"), aliases=("brb",), group="mini", loop_from=ONCE),
    # Spiele
    Command("dice", "roll a die", lambda a, r: _first(frames_dice(a, r)), aliases=("roll",), group="games", loop_from=ONCE),
    Command("coin", "flip a coin", lambda a, r: _first(frames_coin(a, r)), aliases=("flipcoin",), group="games", loop_from=ONCE),
    Command("8ball", "answers a yes/no question", text=lambda a, r: f"(8) {r.choice(_8BALL)}", group="games"),
    # einzeilige Effekte
    Command("sparkle", "sparkly text", line=_build_sparkle_frames, group="text"),
    Command("loading", "loading bar", line=_build_loading_frames, aliases=("load",), group="text", loop_from=ONCE),
    Command("type", "typewriter text", line=_build_typewriter_frames, delay=0.45, group="text", loop_from=ONCE),
]

BY_NAME: dict[str, Command] = {}
for _c in COMMANDS:
    for _n in (_c.name, *_c.aliases):
        BY_NAME[_n] = _c

BANNER_NAMES = ("banner", "b")


def catalog() -> list[dict]:
    items = [{"name": "banner", "group": "banner", "help": "LED text scrolling right to left", "aliases": ["b"], "sample": "GLHF"}]
    items += [{"name": c.name, "group": c.group, "help": c.help, "aliases": list(c.aliases), "sample": c.sample_arg}
              for c in COMMANDS]
    return items


def help_groups(disabled=frozenset()) -> list[tuple[str, list[str]]]:
    """[(Gruppe, [";befehl", ...]), ...] aller aktiven Befehle in Listen-Reihenfolge (fuer ;help)."""
    out: dict[str, list[str]] = {}
    for c in COMMANDS:
        if c.name not in disabled:
            out.setdefault(c.group, []).append(";" + c.name)
    if "banner" not in disabled:
        out["banner"] = [";banner <text>"]
    return list(out.items())


def parse(body: str, disabled=frozenset()):
    """';skull GG' -> ('skull', 'GG'); ';help' -> ('help', ''); sonst None. Aliasse -> Hauptname."""
    raw = (body or "").strip()
    if not raw.startswith(";") or len(raw) < 2 or raw[1].isspace():
        return None
    parts = raw[1:].split(None, 1)
    if not parts:
        return None
    cmd = parts[0].lower()
    arg = parts[1].strip()[:60] if len(parts) > 1 else ""
    if cmd in ("help", "commands", "ry-help"):
        return "help", arg
    if cmd in BANNER_NAMES:
        return (None if "banner" in disabled else ("banner", arg or "GLHF <3"))
    c = BY_NAME.get(cmd)
    if c is None or c.name in disabled:
        return None
    return c.name, arg


def plan(name: str, arg: str, *, loops: int = 2, speed: str = "normal", rng: random.Random | None = None):
    """Was gesendet wird: [(text, pause_danach_s), ...] - das erste Element ersetzt den eigenen Befehl,
    alle weiteren werden mit DERSELBEN id geschickt. None = nichts zu senden."""
    rng = rng or random.Random()
    fac = SPEED_FACTOR.get(speed, 1.0)
    if name == "banner":
        step, delay = BANNER_SPEEDS.get(speed, BANNER_SPEEDS["normal"])
        text = (arg or "GLHF <3").strip()
        frames = frames_marquee(text, step=step, loops=1)
        while len(frames) > BANNER_MAX_EDITS:
            step += 1
            frames = frames_marquee(text, step=step, loops=1)
        return _multi([to_blocks(f) for f in frames], delay)
    c = BY_NAME.get(name)
    if c is None:
        return None
    d = c.delay * fac
    if c.text is not None:
        t = c.text(arg, rng)
        return [(t[:480], 0.0)] if t else None
    if c.line is not None:
        frames = _looped(c.line(arg), loops, c.loop_from)
        if not frames:
            return None
        out = [(f, d) for f in frames]
        if len(out) > 1:                   # wie _multi: das letzte Bild erscheint erst, wenn noch eine Aenderung folgt
            settle(out, frames[-1])
        return out
    frames = c.build(arg, rng) if c.build else []
    if not frames and arg:
        frames = c.build("", rng)          # Text passt nicht ins Bild -> ohne Text spielen
    if not frames:
        return None
    return _multi(_looped([to_blocks(f) for f in uniform(frames)], loops, c.loop_from), d)


def uniform(frames: list[Grid]) -> list[Grid]:
    """Alle Bilder auf dieselbe Hoehe/Breite (mittig, Untertitel-Textzeile bleibt unten) und nie ueber MAX_H.
    Wechselnde Hoehen liessen die Nachricht im Chat (und die Vorschau) springen."""
    if not frames:
        return frames
    split = [(f[:-1], f[-1]) if f and f[-1][:1] == TEXT_ROW else (f, None) for f in frames]
    split = [(g[len(g) - MAX_H:] if len(g) > MAX_H else g, t) for g, t in split]
    h = max(len(g) for g, _ in split)
    w = max((width(g) for g, _ in split if g), default=0)
    out = []
    for g, t in split:
        top = (h - len(g)) // 2
        rows = pad(g, w, top=top, bottom=h - len(g) - top) if g else ["." * w for _ in range(h)]
        out.append(rows + ([t] if t else []))
    return out


def _multi(frames_rows: list[list[str]], delay: float):
    if not frames_rows:
        return None
    out = [(pack_rows(rows), delay) for rows in frames_rows]
    if len(out) > 1:
        settle(out, out[-1][0])
    return out


def preview(name: str, arg: str = "", *, loops: int = 1, speed: str = "normal", seed: int = 7):
    """Fuer die Vorschau im Overlay/auf der Website: Bilder als Zeilenlisten statt gepackter Nachrichten."""
    rng = random.Random(seed)
    c = BY_NAME.get(name)
    if name == "banner":
        step, delay = BANNER_SPEEDS.get(speed, BANNER_SPEEDS["normal"])
        text = (arg or "GLHF <3").strip()
        frames = frames_marquee(text, step=step, loops=1)
        while len(frames) > BANNER_MAX_EDITS:
            step += 1
            frames = frames_marquee(text, step=step, loops=1)
        return {"kind": "grid", "frames": [to_blocks(f) for f in frames], "delay": delay}
    if c is None:
        return None
    d = c.delay * SPEED_FACTOR.get(speed, 1.0)
    if c.text is not None:
        t = c.text(arg, rng)
        return {"kind": "text", "frames": [[t or ";" + name]], "delay": 0}
    if c.line is not None:
        return {"kind": "line", "frames": [[f] for f in _looped(c.line(arg), loops, c.loop_from)], "delay": d}
    frames = (c.build(arg, rng) or (c.build("", rng) if arg else [])) if c.build else []
    return {"kind": "grid", "frames": [to_blocks(f) for f in _looped(uniform(frames), loops, c.loop_from)], "delay": d}
