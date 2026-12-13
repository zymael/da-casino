"""!pasture's picture: every retiree out in the meadow (pasture.BG_PATH), wearing whatever it
retired in. Each horse has its own spot, the same one every time (seeded by its index), so it reads
like a favorite place rather than a random scatter. Further down the field is closer to the
camera, so lower horses are drawn bigger and on top.

Returns None if the background art isn't there, so !pasture falls back to text instead of breaking.
"""

import io
import os
import random

from PIL import Image, ImageDraw, ImageFont

import horse_clothes
import horserace_render
import pasture

GRID_ROWS, GRID_COLS = 4, 4
MAX_SHOWN = GRID_ROWS * GRID_COLS
GRASS_TOP_FRAC = 0.47  # where the meadow starts on the background (the hill line)
NEAR_SCALE, FAR_SCALE = 1.9, 1.0
_FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
_font = ImageFont.truetype(_FONT_PATH, 12)


def _clothes_tuple(worn: dict[str, str]) -> tuple[str, ...]:
    return tuple(worn[slot] for slot in horse_clothes.CLOTHES_SLOTS if slot in worn)


def render_pasture(retirees: list[dict], clothes: dict[int, dict[str, str]], highlight_owner: int | None = None) -> io.BytesIO | None:
    """retirees: db.get_retired_horses dicts. The highlighted owner's horses (the viewer's own) are
    always among the ones shown when there are more than MAX_SHOWN."""
    if not os.path.exists(pasture.BG_PATH):
        return None
    base = Image.open(pasture.BG_PATH).convert("RGBA")
    width, height = base.size
    shown = sorted(retirees, key=lambda r: (r.get("retired_by") != highlight_owner, r["retired_at"] or ""))[:MAX_SHOWN]
    # Spots: the field is a GRID_ROWS x GRID_COLS grid. Longest-retired horses claim theirs first
    # (each tries its own seeded cell, then the next free one), so a horse's spot only moves if an
    # earlier retiree leaves -- and it never does. Who's viewing doesn't change anyone's spot.
    grass_top = int(height * GRASS_TOP_FRAC)
    free = list(range(GRID_ROWS * GRID_COLS))
    cell_of = {}
    for horse in sorted(shown, key=lambda r: r["retired_at"] or ""):
        want = random.Random(horse["horse_index"] * 7919).randrange(GRID_ROWS * GRID_COLS)
        cell = min(free, key=lambda c: (c - want) % (GRID_ROWS * GRID_COLS))
        free.remove(cell)
        cell_of[horse["horse_index"]] = cell
    placed = []
    for horse in shown:
        sprite = horserace_render._horse_sprite(horse["coat"] or "", _clothes_tuple(clothes.get(horse["horse_index"], {})))
        if sprite is None:
            continue
        rng = random.Random(horse["horse_index"] * 104729)
        row, col = divmod(cell_of[horse["horse_index"]], GRID_COLS)
        depth = (row + rng.uniform(0.1, 0.9)) / GRID_ROWS  # 0 far (up by the hill), 1 near (bottom of the frame)
        scale = FAR_SCALE + (NEAR_SCALE - FAR_SCALE) * depth
        img = sprite.resize((max(1, round(sprite.width * scale)), max(1, round(sprite.height * scale))), Image.NEAREST)
        if rng.random() < 0.5:
            img = img.transpose(Image.FLIP_LEFT_RIGHT)
        y = grass_top + int((height - grass_top - img.height - 16) * depth)
        cell_w = width / GRID_COLS
        x = int(col * cell_w + rng.uniform(0, max(0.0, cell_w - img.width)))
        x = max(2, min(width - img.width - 2, x))
        placed.append((y, x, img, horse["name"]))
    placed.sort(key=lambda p: p[0])
    for y, x, img, _name in placed:
        base.alpha_composite(img, (x, y))
    draw = ImageDraw.Draw(base)
    for y, x, img, name in placed:  # after every horse, so nobody's name ends up behind a neighbor
        tw = draw.textlength(name, font=_font)
        tx, ty = x + img.width / 2 - tw / 2, y + img.height + 1
        draw.text((tx, ty), name, font=_font, fill=(255, 255, 255, 255), stroke_width=2, stroke_fill=(30, 50, 30, 255))
    buf = io.BytesIO()
    base.convert("RGB").save(buf, format="PNG")
    buf.seek(0)
    return buf
