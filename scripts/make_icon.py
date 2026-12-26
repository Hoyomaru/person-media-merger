"""Draws the app's icon, app/pmm-app/resources/pmm.ico (build.rs puts it into pmm.exe).

    uv run --no-project --with pillow python scripts/make_icon.py [--preview PNG]

A folder with one person on it: everything of a person in one folder.
"""

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "app" / "pmm-app" / "resources" / "pmm.ico"
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
SCALE = 8  # drawn larger, then shrunk, for smooth edges

BACK = "#0288d1"
FRONT = "#4fc3f7"  # the accent colour of the app (pmm-ui theme.rs)
PERSON = "#1e1e1e"


def draw(size: int) -> Image.Image:
    n = size * SCALE
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def box(x0: float, y0: float, x1: float, y1: float) -> tuple[float, float, float, float]:
        return (x0 * n, y0 * n, x1 * n, y1 * n)

    d.rounded_rectangle(box(0.03, 0.10, 0.48, 0.50), radius=0.07 * n, fill=BACK)  # the tab
    d.rounded_rectangle(box(0.03, 0.19, 0.97, 0.70), radius=0.07 * n, fill=BACK)
    d.rounded_rectangle(box(0.03, 0.28, 0.97, 0.92), radius=0.08 * n, fill=FRONT)
    d.ellipse(box(0.385, 0.36, 0.615, 0.59), fill=PERSON)  # the head
    d.pieslice(box(0.27, 0.63, 0.73, 1.01), 180, 360, fill=PERSON)  # the shoulders
    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--preview", type=Path, help="also write every size side by side to this PNG")
    args = p.parse_args()
    images = [draw(s) for s in SIZES]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    images[-1].save(OUT, sizes=[(s, s) for s in SIZES], append_images=images[:-1])
    if args.preview:
        sheet = Image.new("RGB", (sum(SIZES) + 10 * len(SIZES), 256), "#808080")
        x = 0
        for img in images:
            sheet.paste(img, (x, 0), img)
            x += img.width + 10
        sheet.save(args.preview)


if __name__ == "__main__":
    main()
