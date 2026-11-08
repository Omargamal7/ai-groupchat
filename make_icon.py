"""Draw the AI Group Chat icon: three chat bubbles (the AIs) and a small white one (you).

  python3 make_icon.py shortcut OUT.png   192 px rounded square, for the Termux:Widget shortcut
                                          (save it as ~/.shortcuts/icons/"AI Group Chat.png")
  python3 make_icon.py android RES_DIR    adaptive-icon foregrounds for the Android app
                                          (RES_DIR = android/app/src/main/res)
"""
import os
import sys

from PIL import Image, ImageDraw

BG = (24, 27, 34, 255)   # keep in sync with @color/ic_bg in the Android app
# x, y, w, h, colour, tail on the left?  -- on a 192-unit canvas, back to front
BUBBLES = [
    (22, 30, 96, 52, (16, 163, 127, 255), True),     # green
    (74, 62, 96, 52, (66, 133, 244, 255), False),    # blue
    (30, 98, 96, 52, (217, 119, 87, 255), True),     # orange
    (112, 132, 52, 30, (240, 240, 240, 255), False),  # white (you)
]
ADAPTIVE = [("mdpi", 108), ("hdpi", 162), ("xhdpi", 216), ("xxhdpi", 324), ("xxxhdpi", 432)]


def render(size, background=True, scale=1.0, centre=False):
    """Draw at 4x and scale down for smooth edges. scale < 1 shrinks the bubbles toward the centre;
    centre=True centres the bubbles themselves (they sit a little low on the 192-unit canvas)."""
    w = size * 4
    img = Image.new("RGBA", (w, w), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if background:
        d.rounded_rectangle([0, 0, w - 1, w - 1], radius=int(w * 44 / 192), fill=BG)
    k = w / 192 * scale          # design units -> pixels
    off = (w - 192 * k) / 2      # centre the 192-unit design
    off_y = off - (8 * k if centre else 0)
    for x, y, bw, bh, colour, tail_left in BUBBLES:
        x0, y0, bw, bh = off + x * k, off_y + y * k, bw * k, bh * k
        d.rounded_rectangle([x0, y0, x0 + bw, y0 + bh], radius=int(bh * 0.42), fill=colour)
        if tail_left:
            tail = [(x0 + bw * 0.18, y0 + bh - 2 * k), (x0 + bw * 0.06, y0 + bh + 16 * k), (x0 + bw * 0.40, y0 + bh - 2 * k)]
        else:
            tail = [(x0 + bw * 0.60, y0 + bh - 2 * k), (x0 + bw * 0.94, y0 + bh + 16 * k), (x0 + bw * 0.82, y0 + bh - 2 * k)]
        d.polygon(tail, fill=colour)
    return img.resize((size, size), Image.LANCZOS)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "shortcut"
    if mode == "shortcut":
        out = sys.argv[2] if len(sys.argv) > 2 else "AI Group Chat.png"
        render(192).save(out, optimize=True)
    elif mode == "android":
        res = sys.argv[2]
        for dpi, px in ADAPTIVE:
            folder = os.path.join(res, "mipmap-" + dpi)
            os.makedirs(folder, exist_ok=True)
            # Adaptive icons are 108dp with a 72dp visible area; keep the bubbles inside it.
            render(px, background=False, scale=0.64, centre=True).save(os.path.join(folder, "ic_launcher_foreground.png"), optimize=True)
    else:
        sys.exit(__doc__)
    print("ok")


if __name__ == "__main__":
    main()
