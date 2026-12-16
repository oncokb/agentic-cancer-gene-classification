"""Rebuild the report's font subsets and width table. Not used at runtime.

Source: the static TTF files in ``extras/ttf/`` of the Inter 4.1 release
(https://github.com/rsms/inter/releases/tag/v4.1, SIL Open Font License 1.1, no
reserved font name; see ``LICENSE.txt``). Run from this directory::

    uv run --no-project --with fonttools --with brotli python build_fonts.py <folder with the TTFs>

Writes, per style, a TTF (for the PDF/PNG converter) and a WOFF2 (embedded in
the SVG) with the same glyphs, and ``metrics.json``: advance widths in 1/1000 em,
with which the report measures its text.
"""

import json
import sys
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont

STYLES = {"regular": "Inter-Regular", "semibold": "Inter-SemiBold", "italic": "Inter-SemiBoldItalic"}
# Latin with accents, Greek, and the punctuation and symbols the report uses.
RANGES = [(0x20, 0x7E), (0xA0, 0x17F), (0x391, 0x3C9), (0x2010, 0x2015), (0x2018, 0x201E)]
EXTRA = "•…†‡→←↑↓−≤≥≈×±"


def main(source: Path) -> None:
    here = Path(__file__).parent
    wanted = {c for low, high in RANGES for c in range(low, high + 1)} | {ord(c) for c in EXTRA}
    metrics = {}
    for style, name in STYLES.items():
        options = subset.Options(layout_features=["kern", "mark", "ccmp"], hinting=False,
                                 notdef_outline=True, name_IDs=[0, 1, 2, 4, 6, 13, 14, 16, 17])
        font = TTFont(source / f"{name}.ttf", recalcTimestamp=False)
        subsetter = subset.Subsetter(options)
        subsetter.populate(unicodes=wanted)
        subsetter.subset(font)
        font.save(here / f"{name}.subset.ttf")
        scale = 1000 / font["head"].unitsPerEm
        metrics[style] = {chr(code): round(font["hmtx"][glyph][0] * scale)
                          for code, glyph in sorted(font.getBestCmap().items())}
        font.flavor = "woff2"
        font.save(here / f"{name}.subset.woff2")
    (here / "metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
