"""Builds the README graphics in docs/readme/ (SVG, text drawn as outlines).

Text is converted to vector outlines, so the images look the same on every device and need
no web fonts. Animations are plain CSS inside the SVG (no scripts), and they stop for
people who ask their system for reduced motion.

Fonts (OFL), fetched once with npm:
    npm pack @fontsource/barlow-condensed @fontsource/public-sans
    then unpack both .tgz files and pass the folder that holds them:
    python docs/readme/make_assets.py /path/to/fonts
Needs fonttools (pip install fonttools).
"""

from __future__ import annotations

import sys
from pathlib import Path

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

OUT = Path(__file__).resolve().parent

INK = "#1d2b23"
MUTED = "#5d6a61"
LINE = "#dde3da"
BG = "#f3f6f1"
CARD = "#ffffff"
PURPLE = "#4b3ca7"
RED = "#b3261e"
OCHRE = "#8a6412"
LAVENDER = "#ebe8f7"
PINK = "#f6e3e1"
GREEN = "#e2efe3"


class Face:
    """A font plus fallbacks (Barlow Condensed has no rupee sign, so it borrows Public Sans')."""

    def __init__(self, *paths: Path) -> None:
        self.fonts = [TTFont(p) for p in paths]
        self.cmaps = [f.getBestCmap() for f in self.fonts]
        self.glyphsets = [f.getGlyphSet() for f in self.fonts]

    def _pick(self, ch: str):
        for font, cmap, gs in zip(self.fonts, self.cmaps, self.glyphsets):
            if cmap is not None and ord(ch) in cmap:
                return font, cmap[ord(ch)], gs
        raise KeyError(f"no glyph for {ch!r}")

    def width(self, text: str, size: float, tracking: float = 0) -> float:
        w = 0.0
        for ch in text:
            font, name, _ = self._pick(ch)
            w += font["hmtx"][name][0] * size / font["head"].unitsPerEm + tracking
        return w - (tracking if text else 0)

    def path(self, text: str, x: float, y: float, size: float, tracking: float = 0, anchor: str = "start") -> str:
        if anchor != "start":
            w = self.width(text, size, tracking)
            x -= w if anchor == "end" else w / 2
        parts = []
        cursor = x
        for ch in text:
            font, name, gs = self._pick(ch)
            scale = size / font["head"].unitsPerEm
            pen = SVGPathPen(gs, ntos=_num)
            gs[name].draw(TransformPen(pen, (scale, 0, 0, -scale, cursor, y)))
            if pen.getCommands():
                parts.append(pen.getCommands())
            cursor += font["hmtx"][name][0] * scale + tracking
        return " ".join(parts)


def _num(v: float) -> str:
    """One decimal is plenty at these sizes and keeps the files small."""
    out = f"{v:.1f}".rstrip("0").rstrip(".")
    return "0" if out in ("", "-0") else out


def load_faces(font_dir: Path) -> dict[str, Face]:
    def f(pattern: str) -> Path:
        hits = sorted(font_dir.rglob(pattern))
        if not hits:
            raise SystemExit(f"font {pattern} not found under {font_dir}")
        return hits[0]

    rupee = f("public-sans-latin-ext-700-normal.woff")
    return {
        "display": Face(f("barlow-condensed-latin-800-normal.woff"), rupee),
        "stamp": Face(f("barlow-condensed-latin-700-normal.woff"), rupee),
        "body": Face(f("public-sans-latin-400-normal.woff"), f("public-sans-latin-ext-400-normal.woff")),
        "medium": Face(f("public-sans-latin-500-normal.woff"), f("public-sans-latin-ext-500-normal.woff")),
        "semi": Face(f("public-sans-latin-600-normal.woff"), f("public-sans-latin-ext-600-normal.woff")),
        "bold": Face(f("public-sans-latin-700-normal.woff"), f("public-sans-latin-ext-700-normal.woff")),
    }


def text(face: Face, s: str, x: float, y: float, size: float, fill: str, *, tracking: float = 0,
         anchor: str = "start", cls: str = "") -> str:
    c = f' class="{cls}"' if cls else ""
    return f'<path{c} fill="{fill}" d="{face.path(s, x, y, size, tracking, anchor)}"/>'


def svg(w: int, h: int, body: str, css: str, label: str) -> str:
    reduce = "@media (prefers-reduced-motion: reduce){*{animation:none!important}}"
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" '
            f'role="img" aria-label="{label}"><title>{label}</title>'
            f"<style>{css}{reduce}</style>{body}</svg>\n")


def stamp(F, label: str, sub: str, colour: str, cx: float, cy: float, *, scale: float = 1.0,
          rotate: float = -4, cls: str = "") -> str:
    """A rubber stamp like the ones in the launch video: double border, condensed capitals."""
    big, small = 30 * scale, 12.5 * scale
    w = max(F["stamp"].width(label, big, 1.2 * scale), F["semi"].width(sub, small)) + 34 * scale
    h = (64 if sub else 46) * scale
    x, y = cx - w / 2, cy - h / 2
    c = f' class="{cls}"' if cls else ""
    body = [
        f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{7 * scale:.1f}" fill="{colour}" '
        f'fill-opacity="0.06" stroke="{colour}" stroke-width="{2.4 * scale:.2f}"/>',
        f'<rect x="{x + 4.5 * scale:.1f}" y="{y + 4.5 * scale:.1f}" width="{w - 9 * scale:.1f}" '
        f'height="{h - 9 * scale:.1f}" rx="{4 * scale:.1f}" fill="none" stroke="{colour}" stroke-width="{1.1 * scale:.2f}"/>',
        text(F["stamp"], label, cx, cy + (-1 if sub else 10.5) * scale, big, colour, tracking=1.2 * scale, anchor="middle"),
    ]
    if sub:
        body.append(text(F["semi"], sub, cx, cy + 20 * scale, small, colour, anchor="middle"))
    return f'<g{c} transform="rotate({rotate} {cx:.1f} {cy:.1f})">{"".join(body)}</g>'


def keyframes(name: str, start: float, period: float, *, stamp_in: bool = False, end: float = 0.9) -> str:
    """Appear at `start` seconds into a looping `period`, hold, then fade out near the end."""
    a = 100 * start / period
    b = 100 * (start + (0.22 if stamp_in else 0.12)) / period
    hidden = "opacity:0;transform:scale(1.9)" if stamp_in else "opacity:0"
    shown = "opacity:1;transform:scale(1)" if stamp_in else "opacity:1"
    return (f"@keyframes {name}{{0%,{a:.2f}%{{{hidden}}}{b:.2f}%,{end * 100:.0f}%{{{shown}}}"
            f"{min(99.9, end * 100 + 5):.1f}%,100%{{opacity:0}}}}")


def hero(F) -> str:
    W, H, T = 1280, 440, 13.0
    css = [".a{transform-box:fill-box;transform-origin:center}"]
    out = [f'<rect x="1" y="1" width="{W - 2}" height="{H - 2}" rx="24" fill="{BG}" stroke="{LINE}" stroke-width="2"/>']
    # Left: name and promise
    out.append(text(F["semi"], "OPEN SOURCE  ·  AI ACCOUNTS CLERK FOR INDIAN LOGISTICS", 64, 98, 15, PURPLE, tracking=1.4))
    out.append(text(F["display"], "SettleBot", 60, 208, 118, INK))
    for i, line in enumerate(["Checks every line.", "Holds what it can't prove.", "Pays exactly once."]):
        out.append(text(F["medium"], line, 64, 262 + i * 40, 28, INK))
    out.append(text(F["body"], "₹12 a line, charged only when no person was needed", 64, 396, 17, MUTED))
    # Right: a run in progress
    cx0, cy0, cw, ch = 640, 52, 584, 340
    out.append(f'<rect x="{cx0 + 2}" y="{cy0 + 6}" width="{cw}" height="{ch}" rx="18" fill="{INK}" fill-opacity="0.06"/>')
    out.append(f'<rect x="{cx0}" y="{cy0}" width="{cw}" height="{ch}" rx="18" fill="{CARD}" stroke="{LINE}" stroke-width="1.5"/>')
    for label, x in (("LINE", 664), ("CHECKS", 862), ("VERDICT", 1040)):
        out.append(text(F["semi"], label, x, 88, 12.5, MUTED, tracking=1.2))
    out.append(f'<line x1="{cx0 + 16}" y1="102" x2="{cx0 + cw - 16}" y2="102" stroke="{INK}" stroke-width="1.5"/>')
    rows = [
        ("RAZ*SWIGGY BLR", "Bank line · ₹1,240.00 · Swiggy Limited", "VERIFIED", "posted once", PURPLE, GREEN),
        ("VRL Logistlcs Limited", "Invoice 77 · ₹15,500.00 · 'i' became 'l'", "HELD", "do not pay", RED, PINK),
        ("PAYTM*SHARMA TRD", "Bank line · ₹4,000.00 · no source names a payee", "CANNOT VERIFY", "needs a person", OCHRE, "#f4ecd9"),
        ("VRL Logistics", "Invoice INV-101 · ₹48,000.00 · approved", "PAID", "exactly once", PURPLE, LAVENDER),
    ]
    for i, (title, sub, verdict, vsub, colour, tint) in enumerate(rows):
        y = 106 + i * 70
        start = 0.5 + i * 2.2
        out.append(f'<rect class="r{i}" x="{cx0 + 8}" y="{y + 4}" width="{cw - 16}" height="62" rx="10" fill="{tint}"/>')
        css.append(f".r{i}{{animation:kr{i} {T}s linear infinite}}" + keyframes(f"kr{i}", start + 1.35, T))
        if title.startswith("VRL Logistlcs"):
            # highlight the swapped letter, as the video does
            pre = "VRL Logist"
            hx = 664 + F["semi"].width(pre, 17)
            lw = F["semi"].width("l", 17)
            out.append(f'<rect x="{hx - 1.5:.1f}" y="{y + 16}" width="{lw + 3:.1f}" height="22" rx="3" fill="{RED}" fill-opacity="0.18"/>')
        out.append(text(F["semi"], title, 664, y + 33, 17, INK))
        out.append(text(F["body"], sub, 664, y + 54, 12.5, MUTED))
        for j in range(6):
            sx = 862 + j * 21
            out.append(f'<rect x="{sx}" y="{y + 26}" width="15" height="15" rx="2" fill="none" stroke="{INK}" stroke-width="1.6"/>')
            name = f"c{i}{j}"
            out.append(f'<rect class="{name}" x="{sx + 3}" y="{y + 29}" width="9" height="9" fill="{INK}"/>')
            css.append(f".{name}{{animation:k{name} {T}s linear infinite}}" + keyframes(f"k{name}", start + j * 0.18, T))
        out.append(stamp(F, verdict, vsub, colour, 1110, y + 35, scale=0.82, rotate=-5, cls=f"a s{i}"))
        css.append(f".s{i}{{animation:ks{i} {T}s cubic-bezier(.2,.9,.3,1.3) infinite}}"
                   + keyframes(f"ks{i}", start + 1.25, T, stamp_in=True))
    return svg(W, H, "".join(out), "".join(css),
               "SettleBot: checks every line, holds what it can't prove, pays exactly once")


def stats(F) -> str:
    W, H = 1280, 196
    cards = [
        ("₹12", "a line, charged only when", "no person was needed"),
        ("103 / 104", "hard evaluation lines right,", "none of them unsafe"),
        ("20 / 20", "crash rounds with nothing posted,", "paid or charged twice"),
        ("274", "tests and the evaluation suite", "on Linux and Windows CI"),
    ]
    gap, cw = 16, (W - 3 * 16) / 4
    out, css = [], [".u{animation:up .7s cubic-bezier(.2,.8,.2,1) both}@keyframes up{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}"]
    for i, (big, l1, l2) in enumerate(cards):
        x = i * (cw + gap)
        colour = PURPLE if i == 0 else INK
        out.append(f'<g class="u" style="animation-delay:{0.12 * i:.2f}s">'
                   f'<rect x="{x + 1:.1f}" y="1" width="{cw - 2:.1f}" height="{H - 2}" rx="18" fill="{CARD}" stroke="{LINE}" stroke-width="2"/>'
                   f'<rect x="{x + 1:.1f}" y="1" width="{cw - 2:.1f}" height="6" rx="3" fill="{colour}" fill-opacity="0.85"/>'
                   + text(F["display"], big, x + 28, 104, 72, colour)
                   + text(F["body"], l1, x + 28, 144, 16, MUTED)
                   + text(F["body"], l2, x + 28, 166, 16, MUTED) + "</g>")
    return svg(W, H, "".join(out), "".join(css), "₹12 a line; 103 of 104 evaluation lines right; 20 of 20 crash rounds; 274 tests")


def stamps(F) -> dict[str, str]:
    specs = {
        "verified": ("VERIFIED", "posted once", PURPLE),
        "held-duplicate": ("HELD", "duplicate", RED),
        "held-do-not-pay": ("HELD", "do not pay", RED),
        "cannot-verify": ("CANNOT VERIFY", "needs a person", OCHRE),
    }
    out = {}
    for name, (label, sub, colour) in specs.items():
        w = int(max(F["stamp"].width(label, 30, 1.2), F["semi"].width(sub, 12.5)) + 70)
        out[f"stamp-{name}.svg"] = svg(w, 96, stamp(F, label, sub, colour, w / 2, 48), "", f"{label} {sub}")
    return out


def price_chart(F) -> str:
    W, H = 1280, 352
    x0, x1, vmax = 470, 1180, 220
    px = (x1 - x0) / vmax
    rows = [
        ("Outsourced, simple processing", 50, 80, "₹50–80", MUTED),
        ("Outsourced, with 3-way match and GST checks", 150, 200, "₹150–200", MUTED),
        ("In-house, fully loaded", 120, 120, "about ₹120", MUTED),
        ("SettleBot, only lines finished without a person", 12, 12, "₹12", PURPLE),
    ]
    css = [".g{transform-box:fill-box;transform-origin:left center;animation:grow 1s cubic-bezier(.2,.8,.2,1) both}"
           "@keyframes grow{from{transform:scaleX(0)}to{transform:scaleX(1)}}"]
    out = [f'<rect x="1" y="1" width="{W - 2}" height="{H - 2}" rx="20" fill="{CARD}" stroke="{LINE}" stroke-width="2"/>',
           text(F["semi"], "PRICE PER INVOICE OR BANK LINE", 40, 52, 14, MUTED, tracking=1.3)]
    for i, (label, lo, hi, value, colour) in enumerate(rows):
        y = 84 + i * 58
        strong = colour == PURPLE
        out.append(text(F["semi" if strong else "body"], label, 40, y + 25, 17, INK))
        out.append(f'<rect x="{x0}" y="{y + 6}" width="{x1 - x0}" height="28" rx="6" fill="{BG}"/>')
        bar_colour = PURPLE if strong else "#9aa79e"
        out.append(f'<rect class="g" style="animation-delay:{0.15 * i:.2f}s" x="{x0}" y="{y + 6}" '
                   f'width="{lo * px:.1f}" height="28" rx="6" fill="{bar_colour}"/>')
        if hi > lo:
            out.append(f'<rect class="g" style="animation-delay:{0.15 * i + 0.3:.2f}s" x="{x0 + lo * px:.1f}" y="{y + 6}" '
                       f'width="{(hi - lo) * px:.1f}" height="28" rx="0" fill="{bar_colour}" fill-opacity="0.45"/>')
        vx = x0 + hi * px + 12
        out.append(text(F["display"] if strong else F["semi"], value, vx, y + 27, 24 if strong else 17,
                        PURPLE if strong else INK))
    out.append(text(F["body"], "Outsourced prices: Pazy. In-house: Tally Solutions. The darker part of a bar is the low end of a range.",
                    40, H - 26, 13, MUTED))
    return svg(W, H, "".join(out), "".join(css), "Price per invoice: outsourced ₹50–200, in-house about ₹120, SettleBot ₹12")


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    F = load_faces(Path(sys.argv[1]))
    files = {"hero.svg": hero(F), "stats.svg": stats(F), "price-chart.svg": price_chart(F), **stamps(F)}
    for name, content in files.items():
        (OUT / name).write_text(content, encoding="utf-8")
        print(f"{name}: {len(content) / 1024:.0f} KB")


if __name__ == "__main__":
    main()
