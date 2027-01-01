"""Rebuild docs/readme/film-poster.jpg, the README's still of the launch film with a play button on it.

    python docs/readme/make_film_poster.py

Takes the frame at 2.3 seconds of docs/media/settlebot-film.mp4 ("One of these invoices is a fake.", with both
invoices in view) and draws a play button between the invoices, where the film's own three-second timer appears.
Needs ffmpeg on the PATH and Pillow (`pip install pillow`); neither is needed to run SettleBot. Run it again when the
film changes.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[2]
FILM = ROOT / "docs" / "media" / "settlebot-film.mp4"
OUT = ROOT / "docs" / "readme" / "film-poster.jpg"
AT = "2.3"                              # seconds: the opening line in full, before it fades
SIZE = (1280, 720)
RING = (169, 164, 255, 255)             # the film's lavender
FILL = (16, 18, 34, 240)


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        frame = Path(tmp) / "frame.png"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", AT, "-i", str(FILM), "-frames:v", "1", str(frame)],
                       check=True)
        still = Image.open(frame).convert("RGB").resize(SIZE, Image.LANCZOS)
    scale = 4                           # drawn large and scaled down, for smooth edges
    layer = Image.new("RGBA", (SIZE[0] * scale, SIZE[1] * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx, cy, r, t = 640 * scale, 440 * scale, 50 * scale, 22 * scale
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=FILL, outline=RING, width=6 * scale)
    draw.polygon([(cx - t * 0.62, cy - t), (cx - t * 0.62, cy + t), (cx + t * 1.08, cy)], fill=(255, 255, 255, 255))
    poster = Image.alpha_composite(still.convert("RGBA"), layer.resize(SIZE, Image.LANCZOS)).convert("RGB")
    poster.save(OUT, quality=86, optimize=True, progressive=True)
    print(f"{OUT.relative_to(ROOT)}: {OUT.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
