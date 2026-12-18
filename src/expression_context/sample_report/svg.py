"""A small SVG writer: measured text, escaped values, plain shapes.

Every string goes through ``clean`` and ``escape``, so no value can add markup.
Text is measured with the bundled font's own advance widths (``fonts/metrics.json``),
and the same font is embedded in the document, so it is as wide as planned in a
browser and in the converter.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Tuple
from xml.sax.saxutils import quoteattr
from xml.sax.saxutils import escape as _escape

FONTS = Path(__file__).with_name("fonts")
FILES = {"regular": "Inter-Regular", "semibold": "Inter-SemiBold", "italic": "Inter-SemiBoldItalic"}
ATTRIBUTES = {
    "regular": "",
    "semibold": ' font-weight="600"',
    "italic": ' font-weight="600" font-style="italic"',
}
# Kerning is not measured; leave it a little room.
SLACK = 1.01


@functools.cache
def _metrics() -> Dict[str, Dict[str, int]]:
    return json.loads((FONTS / "metrics.json").read_text())


@functools.cache
def stylesheet() -> str:
    """The document's only CSS: its fonts, inline, so it refers to nothing outside."""
    faces = []
    for style, name in FILES.items():
        data = base64.b64encode((FONTS / f"{name}.subset.woff2").read_bytes()).decode()
        faces.append(
            "@font-face{font-family:Inter;"
            f"font-weight:{400 if style == 'regular' else 600};"
            f"font-style:{'italic' if style == 'italic' else 'normal'};"
            f"src:url(data:font/woff2;base64,{data}) format('woff2')}}")
    return "".join(faces)


@functools.cache
def stylesheet_csp_hash() -> str:
    digest = hashlib.sha256(stylesheet().encode()).digest()
    return f"'sha256-{base64.b64encode(digest).decode()}'"


def clean(value: object) -> str:
    """One line of characters the font has: other whitespace becomes a space,
    control characters go, and anything else unknown is shown as '?'."""
    known = _metrics()["regular"]
    text = " ".join(str(value).split())
    return "".join(c if c in known else "?" for c in text if c.isprintable() or c in known)


def escape(value: object) -> str:
    return _escape(clean(value))


def width(text: str, size: float, style: str = "regular") -> float:
    table = _metrics()[style]
    return SLACK * size * sum(table.get(c, 600) for c in text) / 1000


def wrap(text: object, limit: float, size: float, style: str = "regular") -> List[str]:
    """Lines no wider than ``limit``; a word longer than a line is broken."""
    lines: List[str] = []
    line = ""
    for word in clean(text).split(" "):
        candidate = f"{line} {word}" if line else word
        if width(candidate, size, style) <= limit:
            line = candidate
            continue
        if line:
            lines.append(line)
        while width(word, size, style) > limit and len(word) > 1:
            cut = len(word) - 1
            while cut > 1 and width(word[:cut], size, style) > limit:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        line = word
    return [*lines, line] if line or not lines else lines


def shrink(text: object, limit: float, size: float, style: str = "regular") -> float:
    """The size at which ``text`` fits in ``limit`` on one line, never larger than
    ``size``. For what must be shown whole, such as a gene symbol."""
    natural = width(text, size, style)
    if natural <= limit:
        return size
    size = int(10 * size * limit / natural) / 10
    while size > 1 and width(text, size, style) > limit:
        size -= 0.1
    return round(size, 1)


def fit(text: object, limit: float, size: float, style: str = "regular",
        smallest: float = 8) -> Tuple[str, float]:
    """(text, size) on one line: shrunk first, shortened with an ellipsis last."""
    text = clean(text)
    natural = width(text, size, style)
    if natural <= limit:
        return text, size
    size = max(smallest, int(10 * size * limit / natural) / 10)
    while len(text) > 1 and width(text, size, style) > limit:
        text = text.rstrip("…")[:-1].rstrip() + "…"
    return text, size


def num(value: float) -> str:
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


class Svg:
    def __init__(self, page_width: int) -> None:
        self.page_width = page_width
        self._parts: List[str] = []
        self._ids = 0

    def document(self, height: float, title: str, description: str) -> str:
        size = f"{self.page_width} {num(height)}"
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.page_width}" '
            f'height="{num(height)}" viewBox="0 0 {size}" role="group" '
            'aria-labelledby="report-title report-desc" '
            'font-family="Inter, Helvetica Neue, Arial, sans-serif">'
            f'<title id="report-title">{escape(title)}</title>'
            f'<desc id="report-desc">{escape(description)}</desc>'
            f"<style>{stylesheet()}</style>"
            f'<rect width="{self.page_width}" height="{num(height)}" fill="#fff"/>'
            + "".join(self._parts) + "</svg>\n"
        )

    def text(self, x: float, y: float, value: object, size: float = 12, *, style: str = "regular",
             fill: str = "#1d1f20", anchor: str = "start", halo: bool = False) -> None:
        text = escape(value)
        if not text:
            return
        extra = "" if anchor == "start" else f' text-anchor="{anchor}"'
        if halo:
            extra += ' stroke="#fff" stroke-width="3" stroke-linejoin="round" paint-order="stroke"'
        self._parts.append(f'<text x="{num(x)}" y="{num(y)}" font-size="{num(size)}" '
                           f'fill="{fill}"{ATTRIBUTES[style]}{extra}>{text}</text>')

    def lines(self, x: float, y: float, lines: Iterable[str], size: float, leading: float,
              **options) -> float:
        """Draws the lines from baseline ``y``; returns the baseline after them."""
        for line in lines:
            self.text(x, y, line, size, **options)
            y += leading
        return y

    def paragraph(self, x: float, y: float, value: object, limit: float, size: float = 13,
                  leading: float = 19, *, style: str = "regular", **options) -> float:
        return self.lines(x, y, wrap(value, limit, size, style), size, leading,
                          style=style, **options)

    def rect(self, x: float, y: float, w: float, h: float, fill: str, *,
             stroke: Optional[str] = None, radius: float = 0, opacity: float = 1,
             stroke_width: float = 1) -> None:
        extra = f' stroke="{stroke}" stroke-width="{num(stroke_width)}"' if stroke else ""
        extra += f' rx="{num(radius)}"' if radius else ""
        extra += f' fill-opacity="{opacity:g}"' if opacity != 1 else ""
        self._parts.append(f'<rect x="{num(x)}" y="{num(y)}" width="{num(w)}" height="{num(h)}" '
                           f'fill="{fill}"{extra}/>')

    def line(self, x1: float, y1: float, x2: float, y2: float, stroke: str = "#e7e7ea",
             stroke_width: float = 1, dash: Optional[str] = None) -> None:
        extra = f' stroke-dasharray="{dash}"' if dash else ""
        self._parts.append(f'<path d="M{num(x1)} {num(y1)}L{num(x2)} {num(y2)}" stroke="{stroke}" '
                           f'stroke-width="{num(stroke_width)}" fill="none"{extra}/>')

    def dots(self, points: Iterable[Tuple[float, float]], fill: str, radius: float,
             opacity: float = 1, label: str = "") -> None:
        """Round dots as one path: thousands of them stay small and quick to draw."""
        d = "".join(f"M{num(x)} {num(y)}h0" for x, y in points)
        if d:
            hint = f" data-cohort={quoteattr(label)}" if label else ""
            self._parts.append(f'<path{hint} d="{d}" stroke="{fill}" stroke-width="{num(2 * radius)}" '
                               f'stroke-linecap="round" stroke-opacity="{opacity:g}" fill="none"/>')

    def crosses(self, points: Iterable[Tuple[float, float]], stroke: str, radius: float) -> None:
        d = num(2 * radius)
        path = "".join(f"M{num(x - radius)} {num(y - radius)}l{d} {d}m-{d} 0l{d} -{d}"
                       for x, y in points)
        if path:
            self._parts.append(f'<path d="{path}" stroke="{stroke}" stroke-width="1.1" '
                               f'fill="none"/>')

    def diamond(self, x: float, y: float, radius: float, fill: str) -> None:
        """The sample's marker everywhere: the only diamond in the report."""
        r = num(radius)
        self._parts.append(f'<path d="M{num(x)} {num(y - radius)}l{r} {r}l-{r} {r}l-{r} -{r}z" '
                           f'fill="{fill}" stroke="#fff" stroke-width="1.2"/>')

    @contextmanager
    def panel(self, x: float, y: float, w: float, h: float, title: str,
              description: str, *, kind: str = "", data: str = "") -> Iterator[None]:
        """A titled group. ``data-box`` is its extent: nothing in it may go outside
        (the tests check that)."""
        self._ids += 1
        name = f"panel-{self._ids}"
        box = " ".join(num(v) for v in (x, y, w, h))
        self._parts.append(
            f'<g data-kind={quoteattr(kind)} data-values={quoteattr(data)} role="group" aria-labelledby="{name}-title {name}-desc" data-box={quoteattr(box)}>'
            f'<title id="{name}-title">{escape(title)}</title>'
            f'<desc id="{name}-desc">{escape(description)}</desc>')
        yield
        self._parts.append("</g>")
