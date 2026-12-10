"""Draw the app icon: C9 bulbs hanging along a roof peak, on the page's dark background.
Writes web/icons/ (PNG sizes for iOS, Android and the browser tab). Run:  .venv/bin/python tools/make_icons.py
Needs Pillow (a development tool only; the service just serves the PNGs)."""
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

S = 1024                                         # drawn at this size, then scaled down
OUT = Path(__file__).resolve().parent.parent / "web" / "icons"
BG_TOP, BG_BOTTOM = (38, 46, 58), (22, 27, 35)    # the page's --card to a little darker than --bg
WIRE = (74, 85, 102)
# Christmas classic multi-colour, as the page shows it, plus warm white
COLOURS = ["#ff3b30", "#34c759", "#ffb400", "#4f7bff", "#ff3b30", "#34c759"]
PEAK = [(118, 600), (512, 262), (906, 600)]      # the roof; bulbs hang into the maskable safe circle (radius 410)


def hexrgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


def along(pts, n, pad=0.08):
    """n points spread along the polyline (leaving a little wire at each end), with the downward normal."""
    seg = [math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    total = sum(seg)
    out = []
    for k in range(n):
        at = total * (pad + (1 - 2 * pad) * k / (n - 1))
        i = 0
        while at > seg[i] and i < len(seg) - 1:
            at -= seg[i]
            i += 1
        (x0, y0), (x1, y1) = pts[i], pts[i + 1]
        f = at / seg[i]
        dx, dy = (x1 - x0) / seg[i], (y1 - y0) / seg[i]
        nx, ny = 0.0, 1.0                             # bulbs hang straight down
        out.append((x0 + (x1 - x0) * f, y0 + (y1 - y0) * f, nx, ny))
    return out


def bulb_shape(cx, cy, nx, ny, size):
    """A C9 bulb hanging from (cx, cy) along the normal: a teardrop, round end up, point down."""
    pts = []
    for i in range(80):
        t = 2 * math.pi * i / 80
        u = math.sin(t) * math.sin(t / 2) * 0.62      # across
        v = 1 - math.cos(t)                           # 0 at the point... 2 at the round end
        # put the round end near the socket and the point away from it
        along_n = (2.0 - v) * size * 0.72 + size * 0.35
        across = u * size
        pts.append((cx + nx * along_n + ny * across, cy + ny * along_n - nx * across))
    return pts


def draw():
    img = Image.new("RGB", (S, S))
    px = ImageDraw.Draw(img)
    for y in range(S):                                # a soft vertical gradient
        f = y / (S - 1)
        px.line([(0, y), (S, y)], fill=tuple(round(a + (b - a) * f) for a, b in zip(BG_TOP, BG_BOTTOM)))
    spots = along(PEAK, len(COLOURS))

    glow = Image.new("RGB", (S, S), (0, 0, 0))
    g = ImageDraw.Draw(glow)
    for (x, y, nx, ny), c in zip(spots, COLOURS):
        cx, cy = x + nx * 95, y + ny * 95
        g.ellipse([cx - 80, cy - 80, cx + 80, cy + 80], fill=hexrgb(c))
    glow = glow.filter(ImageFilter.GaussianBlur(46))
    img = Image.blend(img, Image.composite(glow, img, glow.convert("L").point(lambda v: min(255, v * 2))), 0.7)

    d = ImageDraw.Draw(img)
    d.line(PEAK, fill=WIRE, width=20, joint="curve")
    for (x, y, nx, ny), c in zip(spots, COLOURS):
        # socket: a short dark block from the wire along the normal
        d.rounded_rectangle([x - 15, y - 4, x + 15, y + 36], radius=5, fill=(58, 67, 82))
        d.polygon(bulb_shape(x, y + 14, nx, ny, 66), fill=hexrgb(c))
        # a small highlight on the round end
        hx, hy = x - 18, y + 84
        d.ellipse([hx - 11, hy - 17, hx + 11, hy + 17], fill=tuple(min(255, v + 90) for v in hexrgb(c)))
    return img


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    big = draw()
    for name, size in [("icon-512.png", 512), ("icon-192.png", 192), ("apple-touch-icon.png", 180), ("favicon-64.png", 64)]:
        big.resize((size, size), Image.LANCZOS).save(OUT / name, optimize=True)
    print("wrote", ", ".join(sorted(p.name for p in OUT.glob("*.png"))))


if __name__ == "__main__":
    main()
