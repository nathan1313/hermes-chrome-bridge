#!/usr/bin/env python3
"""Generate the four icon PNGs for the Hermes Chrome Bridge extension.

Renders a teal rounded square with a stylized "H" — recognisable at all
sizes including 16×16 (favicon-grade).
"""
from PIL import Image, ImageDraw
import os

SIZES = [16, 32, 48, 128]
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "icons")
os.makedirs(OUT, exist_ok=True)

# Deep teal #008774, with a slightly darker stroke for contrast
TEAL = (0, 135, 116, 255)
TEAL_DARK = (0, 74, 60, 255)
WHITE = (255, 255, 255, 255)


def render(size: int) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # Rounded square background
    pad = max(1, size // 16)
    r = max(2, size // 5)
    d.rounded_rectangle((pad, pad, size - pad - 1, size - pad - 1), radius=r, fill=TEAL)

    # "H" — two vertical bars and a crossbar.
    # Stroke widths and positions are computed for legibility at each size.
    bar_w = max(1, size // 8)
    bar_inset = max(2, size // 4)
    cross_h = max(1, size // 8)
    cross_y = size // 2 - cross_h // 2

    left_x = bar_inset
    right_x = size - bar_inset - bar_w
    d.rectangle((left_x, bar_inset, left_x + bar_w, size - bar_inset), fill=WHITE)
    d.rectangle((right_x, bar_inset, right_x + bar_w, size - bar_inset), fill=WHITE)
    d.rectangle((left_x, cross_y, right_x + bar_w, cross_y + cross_h), fill=WHITE)

    # Subtle dark border for definition on light backgrounds
    d.rounded_rectangle((pad, pad, size - pad - 1, size - pad - 1), radius=r, outline=TEAL_DARK, width=max(1, size // 32))
    return img


for s in SIZES:
    img = render(s)
    img.save(os.path.join(OUT, f"icon{s}.png"), "PNG", optimize=True)
    print(f"wrote icon{s}.png ({s}×{s})")
