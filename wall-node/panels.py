"""The panels layout: one column per bird, with when it was heard above the
picture and its common name below.

- 2..N birds heard lately -> a column each, first heard on the left.
- 1 bird                  -> it shares the frame with a common local bird.
- none for a while        -> the last one stays: "It's been 15+ minutes since the..."

Hardware-free like renderer.py, so it runs in mock mode on a laptop.
"""
from __future__ import annotations

import json
import random
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from renderer import _font, _pick_pose, _smart_fill, cutout_for

HOUR, DAY = 3600, 86400
QUIET_STEPS = (HOUR, 3 * HOUR, 12 * HOUR)   # after the first one; then every day
COMMON_FILE = "common.json"                 # written by `birdlistener art`
MARGIN = 16


# --- what to say --------------------------------------------------------------

def heard_caption(when: str | None) -> str:
    return f"Heard at\n{when}" if when else "Just heard"


def quiet_step(elapsed: float, first: float) -> int:
    """How long to say it has been: the last step passed. The panel is only
    redrawn when this changes, so the steps get further apart."""
    if elapsed >= DAY:
        return int(elapsed // DAY) * DAY
    return int(max([first] + [s for s in QUIET_STEPS if first < s <= elapsed]))


def quiet_caption(step: int) -> str:
    n, unit = ((step // DAY, "day") if step >= DAY
               else (step // HOUR, "hour") if step >= HOUR
               else (max(1, step // 60), "minute"))
    return f"It's been {n}+ {unit}{'' if n == 1 else 's'}\nsince the..."


def common_caption(place: str) -> str:
    return f"Here's another common\nbird {'in ' + place if place else 'around here'}"


def pick_common(cutouts_dir: Path, exclude: set[str]) -> dict | None:
    """A likely local bird that we have a picture of and isn't on screen."""
    try:
        species = json.loads((cutouts_dir / COMMON_FILE).read_text())
    except (OSError, ValueError):
        return None
    pool = [s for s in species if s["scientific"].lower() not in exclude
            and cutout_for(cutouts_dir, s["scientific"], 1)]
    return dict(random.choice(pool)) if pool else None


# --- drawing --------------------------------------------------------------------

def _bold(fonts_dir: Path, size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.truetype(str(fonts_dir / "panel.ttf"), size)
    except Exception:  # noqa: BLE001  (missing font, or Pillow without freetype)
        return _font(fonts_dir, size)


def _wrap(draw, text: str, font, width: float, max_lines: int, hyphens: bool) -> list[str] | None:
    """`text` on as few lines as fit `width`, split so they're about even: at
    spaces, and at hyphens too if asked. None if it doesn't fit."""
    words = re.findall(r"\s*[^\s-]+-?|-" if hyphens else r"\s*\S+", text.strip())

    def split(i: int, lines: int):
        """(widest line, lines) for words[i:] on exactly `lines` lines."""
        if lines == 1:
            line = "".join(words[i:]).strip()
            return draw.textlength(line, font=font), [line]
        best = None
        for j in range(i + 1, len(words) - lines + 2):
            head = "".join(words[i:j]).strip()
            rest, tail = split(j, lines - 1)
            widest = max(draw.textlength(head, font=font), rest)
            if best is None or widest < best[0]:
                best = widest, [head] + tail
        return best

    for lines in range(1, min(max_lines, len(words)) + 1):
        widest, out = split(0, lines)
        if widest <= width:
            return out
    return None


def _fit_names(draw, names, fonts_dir, width, start: int, min_size: int = 14):
    """One font size for every name, the largest at which they all fit two lines
    (three in the narrow columns of four or more birds)."""
    narrow = len(names) > 3
    for size in range(start, min_size - 1, -1):
        font = _bold(fonts_dir, size)
        wrapped = [_wrap(draw, n, font, width, 3 if narrow else 2, narrow) for n in names]
        if all(wrapped):
            return font, wrapped
    return font, [w or [n] for w, n in zip(wrapped, names)]


def _fit_captions(draw, captions, fonts_dir, width, start: int, min_size: int = 12):
    lines = [c.split("\n") for c in captions]
    for size in range(start, min_size - 1, -1):
        font = _bold(fonts_dir, size)
        if all(draw.textlength(l, font=font) <= width for ls in lines for l in ls):
            break
    return font, lines


def _draw_lines(draw, lines, font, cx: float, y: int, line_h: int) -> None:
    for line in lines:
        draw.text((round(cx - draw.textlength(line, font=font) / 2), y), line, fill=(0, 0, 0), font=font)
        y += line_h


def _picture(bird: dict, cutouts_dir: Path, w: int, h: int, fly_prob: float) -> Image.Image | None:
    """The bird's cutout scaled to fit w x h; its Audubon plate if there's none."""
    pose = _pick_pose(cutouts_dir, bird["scientific"], fly_prob)
    path = cutout_for(cutouts_dir, bird["scientific"], pose)
    if path:
        img = Image.open(path).convert("RGBA")
        img = img.crop(img.getchannel("A").point(lambda a: 255 if a > 40 else 0).getbbox())
        scale = min(w / img.width, h / img.height)
        return img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                          Image.LANCZOS)
    plate = bird.get("plate_path")
    if plate and Path(plate).exists():
        img = _smart_fill(plate, Image.open(plate), w, h)
        # Cream paper to white, or it dithers into yellow and red specks.
        return ImageOps.autocontrast(img, cutoff=(0, 40)).convert("RGBA")
    return None


def compose_panels(width: int, height: int, birds: list[dict], cutouts_dir: Path, fonts_dir: Path,
                   *, fly_prob: float = 0.0) -> Image.Image:
    """Draw birds left to right in the order given. Each is a dict with
    scientific, common, caption and optionally plate_path."""
    canvas = Image.new("RGB", (width, height), (255, 255, 255))
    if not birds:
        return canvas
    draw = ImageDraw.Draw(canvas)
    draw.fontmode = "1"   # no grey edges: they'd dither into coloured specks
    col = width / len(birds)
    inner = int(col) - 2 * MARGIN

    name_font, names = _fit_names(draw, [b.get("common") or b["scientific"] for b in birds],
                                  fonts_dir, inner, height // 12)
    cap_font, captions = _fit_captions(draw, [b.get("caption") or "" for b in birds],
                                       fonts_dir, inner, min(height // 19, name_font.size * 4 // 5))
    cap_line, name_line = round(cap_font.size * 1.25), round(name_font.size * 1.15)
    cap_y = MARGIN
    names_y = height - MARGIN - name_line * max(len(n) for n in names)
    art_y = cap_y + cap_line * max(len(c) for c in captions) + MARGIN
    art_h = names_y - MARGIN // 2 - art_y

    for i, bird in enumerate(birds):
        cx = col * (i + 0.5)
        _draw_lines(draw, captions[i], cap_font, cx, cap_y, cap_line)
        _draw_lines(draw, names[i], name_font, cx, names_y, name_line)
        pic = _picture(bird, cutouts_dir, inner, art_h, fly_prob)
        if pic:
            canvas.paste(pic, (round(cx - pic.width / 2), art_y + (art_h - pic.height) // 2), pic)
        else:
            _draw_lines(draw, ["(no picture yet)"], cap_font, cx, art_y + art_h // 2, cap_line)
        if i:
            for y in range(MARGIN, height - MARGIN, 4):
                draw.rectangle([round(col * i), y, round(col * i), y + 1], fill=(0, 0, 0))
    return canvas
