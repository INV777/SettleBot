"""Regenerate the README illustrations and charts with the console's bundled fonts.

    python -m pip install fonttools brotli
    python docs/readme/make_assets.py

Glyph outlines and local SVG fragments render without scripts or network access on
both GitHub themes. Animations are optional. The static view contains every result.
"""
from __future__ import annotations

from html import escape
from pathlib import Path

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[1]
STATIC = ROOT / "settlebot" / "web" / "static"
BG = "#101421"
INK = "#f2f4fc"
SOFT = "#bcc5df"
LINE = "#303750"
ACCENT = "#a9afff"
MINT = "#65e8c4"
AMBER = "#ffd18b"
RED = "#ff949f"


class Face:
    """A font and its extended Latin subset, including the rupee sign."""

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


def family(weight: int) -> Face:
    return Face(*(STATIC / "fonts" / f"public-sans-{subset}-{weight}-normal.woff2"
                  for subset in ("latin", "latin-ext")))


def text(face: Face, s: str, x: float, y: float, size: float, fill: str = INK, *,
         tracking: float = 0, anchor: str = "start") -> str:
    return f'<path fill="{fill}" d="{face.path(s, x, y, size, tracking, anchor)}"/>'


def svg(w: int, h: int, label: str, body: str, css: str = "") -> str:
    styles = f"<style>@media (prefers-reduced-motion:no-preference){{{css}}}</style>" if css else ""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
            f'viewBox="0 0 {w} {h}" width="{w}" height="{h}" role="img" aria-label="{escape(label)}">'
            f'<title>{escape(label)}</title>{styles}{body}</svg>\n')


def plate(h: int) -> str:
    return (f'<rect x="1" y="1" width="1198" height="{h - 2}" rx="22" fill="{BG}" '
            f'stroke="{LINE}" stroke-width="2"/>')


def fragment(filename: str) -> str:
    source = (STATIC / filename).read_text(encoding="utf-8")
    return source.split(">", 1)[1].rsplit("</svg>", 1)[0]


def hero(bold: Face, semi: Face) -> str:
    # Use the same illustration and mark as the console. The shield lifts once on load.
    body = (
        '<defs><linearGradient id="night" x1="0" y1=".6" x2="1" y2=".2">'
        '<stop stop-color="#101422"/><stop offset="1" stop-color="#1b2050"/></linearGradient></defs>'
        '<rect width="1200" height="428" rx="22" fill="url(#night)"/>'
        '<g transform="translate(51 47) scale(1.52)">' + fragment("mark.svg") + '</g>'
        + text(bold, "SettleBot", 118, 90, 45, tracking=-1.7)
        + text(bold, "Verify the payee.", 52, 209, 74, tracking=-2.8)
        + text(bold, "Pay once.", 52, 291, 74, MINT, tracking=-2.8)
        + text(semi, "Bank reconciliation and invoice review", 56, 364, 26, SOFT, tracking=-.5)
        + '<g transform="translate(564 -6) scale(1.16)" fill="none">'
        + fragment("ledger.svg") + '</g>'
    )
    css = (".approval{animation:approve .8s cubic-bezier(.2,.8,.2,1) both}"
           "@keyframes approve{from{opacity:.35;transform:translateY(-20px)}to{opacity:1;transform:translateY(0)}}")
    return svg(1200, 428, "SettleBot. Verify the payee. Pay once. Bank reconciliation and invoice review.", body, css)


def stats(bold: Face, semi: Face) -> str:
    # Keep the graphic tied to the published evaluation table when cases are added.
    report = (ROOT / "evals" / "RESULTS.md").read_text(encoding="utf-8")
    row = next(line for line in report.splitlines() if line.startswith("| **Total**"))
    cases, lines, right, abstained, wrong, unsafe = (int(x.strip(" *")) for x in row.split("|")[2:8])
    assert right + abstained + wrong == lines
    label = (f"{cases} evaluation cases. {right} of {lines} lines correct, {abstained} abstentions, "
             f"{wrong} wrong answers, {unsafe} unsafe answers.")
    content = [
        plate(238),
        text(semi, f"{cases} evaluation cases", 48, 58, 26, SOFT),
        text(bold, f"{right} / {lines}", 46, 140, 70, MINT, tracking=-2.4),
        text(semi, "lines correct", 50, 193, 25, SOFT),
        text(semi, f"{abstained} unresolved", 455, 193, 24, AMBER),
        text(semi, f"{wrong} wrong", 729, 193, 24, SOFT),
        text(semi, f"{unsafe} unsafe", 965, 193, 24, SOFT),
    ]
    cols = (lines + 3) // 4
    step = 705 / cols
    for i in range(lines):
        x = 456 + (i % cols) * step
        y = 42 + (i // cols) * 27
        colour = MINT if i < right else AMBER if i < right + abstained else RED
        content.append(f'<rect x="{x:.1f}" y="{y}" rx="4" width="{step * .76:.1f}" height="20" fill="{colour}"/>')
    return svg(1200, 238, label, "".join(content))


def stamps(semi: Face) -> dict[str, str]:
    paths = {
        "verified": ("Verified", MINT, "M1 10l6 6L20 2"),
        "held-duplicate": ("Duplicate", RED, "M3 3h10v10H3zM8 17v2h11V8h-2"),
        "held-do-not-pay": ("Do not pay", RED, "M4 4l13 13M4 17 17 4"),
        "cannot-verify": ("Cannot verify", AMBER, "M5 5a5.5 5.5 0 1 1 8 5q-3 1-3 4m0 5v.1"),
    }
    files = {}
    for key, (label, colour, mark) in paths.items():
        body = (
            f'<rect x="1" y="1" width="217" height="54" rx="10" fill="{BG}"/>'
            f'<rect x="1" y="1" width="217" height="54" rx="10" fill="{colour}" opacity=".09"/>'
            f'<path transform="translate(17 18)" stroke="{colour}" fill="none" stroke-width="3" '
            f'stroke-linecap="round" stroke-linejoin="round" d="{mark}"/>'
            + text(semi, label, 51, 36, 22, colour, tracking=-.3))
        files[f"stamp-{key}.svg"] = svg(219, 56, label, body)
    return files


def price_chart(bold: Face, semi: Face) -> str:
    rows = [
        ("SettleBot · eligible line", 12, 12, "₹12"),
        ("Basic outsourcing", 50, 80, "₹50–80"),
        ("In-house estimate", 120, 120, "₹120"),
        ("Matching and GST checks", 150, 200, "₹150–200"),
    ]
    out = [
        plate(392),
        text(bold, "Cost comparison", 46, 65, 36, tracking=-1.1),
        text(semi, "Indian rupees", 1154, 62, 22, SOFT, anchor="end"),
    ]
    for value in range(0, 201, 50):
        x = 414 + value * 2.9
        out.append(f'<path d="M{x} 105v213" stroke="{LINE}" stroke-width="2"/>')
        out.append(text(semi, str(value), x, 358, 21, SOFT, anchor="middle"))
    for i, (label, low, high, amount) in enumerate(rows):
        y = 127 + i * 57
        colour = ACCENT if i else MINT
        out.append(text(semi, label, 48, y + 8, 24, INK if i else MINT))
        out.append(f'<rect x="414" y="{y - 9}" width="{low * 2.9:.1f}" height="18" rx="4" fill="{colour}"/>')
        if low < high:
            out.append(f'<rect x="{414 + low * 2.9:.1f}" y="{y - 9}" width="{(high - low) * 2.9:.1f}" '
                       f'height="18" rx="3" opacity=".48" fill="{colour}"/>')
        out.append(text(bold, amount, 1154, y + 9, 25, INK if i else MINT, anchor="end"))
    return svg(1200, 392, "SettleBot ₹12 per eligible line. Published benchmarks ₹50–200 per invoice.", "".join(out))


def main() -> None:
    bold, semi = family(700), family(600)
    files = {"hero.svg": hero(bold, semi), "stats.svg": stats(bold, semi),
             "price-chart.svg": price_chart(bold, semi), **stamps(semi)}
    for name, content in files.items():
        (OUT / name).write_text(content, encoding="utf-8", newline="\n")
        print(f"{name}: {len(content) / 1024:.0f} KB")


if __name__ == "__main__":
    main()
