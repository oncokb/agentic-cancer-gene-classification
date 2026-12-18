"""The report as one SVG, drawn from a stored result.

``render_svg`` is pure and deterministic: the same result, sample details and
reference give the same bytes. Distributions come from the reference bundle only
if it is the one the result was made with; otherwise they are left out, with a note.
Coordinates are SVG units (1224 wide, drawn as 8.5 inches in the PDF).
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from src.expression_context.sample_analysis.models import (
    AnalysisResult,
    Candidate,
    Comparison,
    LineageGroupScore,
)
from src.expression_context.sample_analysis.reference import Reference
from src.expression_context.sample_report import words
from src.expression_context.sample_report.svg import Svg, fit, shrink, width, wrap

WIDTH = 1224
MARGIN = 32
CONTENT = WIDTH - 2 * MARGIN
GAP = 16
HALF = (CONTENT - GAP) / 2

NAVY, SLATE, KICKER = "#1d2d3d", "#2c455d", "#416180"
INK, SOFT, FAINT = "#1d1f20", "#424244", "#5d5d60"
GRID, BORDER, OTHER = "#e7e7ea", "#d5d5d6", "#d4d4d7"
SAMPLE = "#c2410c"
DECLARED, DECLARED_BOX = "#597ea3", "#94bce3"
NEIGHBOR, NEIGHBOR_BOX = "#6b4c9a", "#c3b1e1"
POOLED, POOLED_BOX = "#7a7a7d", "#d4d4d7"
CAUTION, CAUTION_FILL = "#9a5b00", "#fff8eb"

# 32 hues for 32 cohorts. They can't all be told apart, so the map also carries
# each cohort's code.
PALETTE = (
    "#4e79a7", "#8c6bb1", "#d6604d", "#e08214", "#5aae61", "#1b7837", "#c51b7d", "#b15928",
    "#762a83", "#35978f", "#f4a582", "#b2182b", "#ef6548", "#2d004b", "#9970ab", "#01665e",
    "#7fbc41", "#4d9221", "#878787", "#bf812d", "#8c510a", "#dfc27d", "#2166ac", "#80cdc1",
    "#de77ae", "#416180", "#66a61e", "#1f9fb5", "#a6761d", "#4393c3", "#e7298a", "#525252",
)

BOX_QUANTILES = (0.05, 0.25, 0.5, 0.75, 0.95)
TPM_TICKS = (0, 1, 10, 100, 1_000, 10_000, 100_000)
MAX_DOTS = 250  # per row of a gene panel


@dataclass(frozen=True)
class SampleInfo:
    """What the header shows besides the result. ``sample_id`` and ``assay`` were
    typed by the uploader."""

    run_id: str
    sample_id: str
    analyzed_at: Optional[datetime] = None
    assay: Optional[str] = None


@dataclass(frozen=True)
class Report:
    svg: bytes
    height: float
    # False: the reference was not the result's, so nothing was drawn from it.
    has_reference: bool


@dataclass(frozen=True)
class _Style:
    label: str
    dots: str
    box: str


@dataclass
class _Row:
    """One distribution of a gene, and the sample's comparison with it."""

    style: _Style
    cohorts: Sequence[str]
    comparison: Optional[Comparison]
    n: Optional[int]
    box: Optional[List[float]] = None
    dots: List[float] = field(default_factory=list)


class _Context:
    def __init__(self, result: AnalysisResult, sample: SampleInfo,
                 reference: Optional[Reference]) -> None:
        self.custom = False
        self.result = result
        self.sample = sample
        matches = reference is not None and reference.bundle_id == result.versions.bundle_id
        self.reference = reference if matches else None
        self.reference_changed = reference is not None and not matches
        self.declared = list(result.declared_cancer.cohorts)
        discordant = result.discordance.state == "discordant"
        self.neighbor = result.discordance.top_other_cohort if discordant else None


def render_svg(result: AnalysisResult, sample: SampleInfo,
               reference: Optional[Reference] = None, *, extras: Sequence[dict] = (),
               custom: bool = False) -> Report:
    context = _Context(result, sample, reference)
    context.custom = custom
    svg = Svg(WIDTH)
    y = 0.0
    for section in SECTIONS:
        y = section(svg, context, y)
    if extras:
        y = _appendix(svg, y, extras)
    document = svg.document(
        y, "RNA sample report",
        "Research use only. Placement among TCGA cohorts, lineage markers and ranked ADC targets "
        "of one RNA sample.")
    return Report(document.encode("utf-8"), y, context.reference is not None)


# --------------------------------------------------------------------- helpers


def _heading(svg: Svg, y: float, kicker: str, title: str, caption: str) -> float:
    svg.text(MARGIN, y + 34, kicker.upper(), 11, style="semibold", fill=KICKER)
    svg.text(MARGIN, y + 62, title, 24, style="semibold")
    return svg.paragraph(MARGIN, y + 84, caption, CONTENT, 13, 18, fill=FAINT) + 2


def _reference_note(svg: Svg, context: _Context, y: float, what: str) -> float:
    if context.reference_changed:
        return _note(svg, y, [
            f"{what} not drawn: this result was made with other reference data than is loaded now, and "
            "the two must not be mixed. The numbers shown are the stored ones. Re-run the analysis "
            "for a complete report."], "Reference data changed")
    return _note(svg, y, [f"{what} not drawn: the reference data is not loaded on this server. The "
                          "numbers shown are the stored ones."], "Reference data unavailable")


def _note(svg: Svg, y: float, items: Sequence[str], title: str) -> float:
    blocks = [wrap(item, CONTENT - 48, 13) for item in items]
    height = 40 + sum(18 * len(b) + 4 for b in blocks)
    with svg.panel(MARGIN, y, CONTENT, height, title, "Points to keep in mind"):
        svg.rect(MARGIN, y, CONTENT, height, CAUTION_FILL, stroke=CAUTION, radius=4)
        svg.text(MARGIN + 14, y + 22, title, 13, style="semibold", fill=CAUTION)
        line = y + 42
        for block in blocks:
            svg.text(MARGIN + 16, line, "•", 13, fill=CAUTION)
            line = svg.lines(MARGIN + 30, line, block, 13, 18, fill=INK) + 4
    return y + height


def _x(value: float) -> float:
    return math.log2(value + 1)


def _tick(value: int) -> str:
    return f"{value:,}"


# ------------------------------------------------------------- header, tiles


def _header(svg: Svg, context: _Context, y: float) -> float:
    result, sample = context.result, context.sample
    svg.rect(MARGIN, 20, CONTENT, 32, NAVY)
    svg.text(WIDTH / 2, 41, "RESEARCH USE ONLY  ·  NOT FOR CLINICAL DECISION-MAKING", 13,
             style="semibold", fill="#fff", anchor="middle")
    svg.text(MARGIN, 88, "RNA SEQUENCING · COMPARISON WITH TCGA TUMORS", 11, style="semibold",
             fill=KICKER)
    svg.text(MARGIN, 124, "RNA sample report" + (" · Custom ranking" if context.custom else ""), 34, style="semibold")
    svg.text(MARGIN, 148, "Cohort placement, lineage markers and ranked ADC targets", 14, fill=SOFT)
    right = WIDTH - MARGIN
    svg.text(right, 88, "Sample ID", 11, fill=FAINT, anchor="end")
    lines = wrap(sample.sample_id, 520, 20, "semibold")
    bottom = svg.lines(right, 112, lines, 20, 24, style="semibold", anchor="end")
    y = max(166, bottom)
    svg.line(MARGIN, y, right, y, SLATE, 2)

    versions = result.versions
    sizes = {}
    if context.reference is not None:
        sizes = {c: context.reference.cohort_size([c]) for c in context.declared}
    else:  # any comparison with exactly the declared cohort carries its size
        for candidate in result.candidates:
            found = candidate.expression.declared
            if found is not None and len(found.cohorts) == 1:
                sizes = {found.cohorts[0]: found.n_samples}
                break
    cohorts = ", ".join(
        f"{c} (n = {sizes[c]:,})" if c in sizes else c for c in context.declared
    ) or "None in the reference"
    pooled = next((c.expression.all_cohorts for c in result.candidates
                   if c.expression.all_cohorts is not None), None)
    if pooled is not None:
        everything = f"{len(pooled.cohorts)} cohorts (n = {pooled.n_samples:,})"
    elif context.reference is not None:
        names = context.reference.cohorts
        everything = f"{len(names)} cohorts (n = {context.reference.cohort_size(names):,})"
    else:
        everything = "Not stated"
    when = sample.analyzed_at
    if when is not None and when.tzinfo is not None:
        when = when.astimezone(timezone.utc)
    cells = [
        ("Declared cancer type", words.declared(result)),
        ("Compared with", cohorts),
        ("All reference cohorts", everything),
        ("Analyzed", when.strftime("%Y-%m-%d %H:%M UTC") if when else "Not recorded"),
        ("Assay", sample.assay or "Not stated"),
        ("Versions", f"Reference {versions.bundle_id[:12]} · method {versions.config_version} "
                     f"· knowledge base {versions.knowledge_base_version}"),
    ]
    column = CONTENT / 3
    for start in range(0, len(cells), 3):
        row = cells[start:start + 3]
        texts = [wrap(value, column - 24, 13, "semibold") for _, value in row]
        height = 30 + 17 * max(len(t) for t in texts)
        for i, ((label, _), lines) in enumerate(zip(row, texts, strict=True)):
            x = MARGIN + i * column
            svg.text(x, y + 20, label, 11, fill=FAINT)
            svg.lines(x, y + 37, lines, 13, 17, style="semibold")
        y += height
        svg.line(MARGIN, y, right, y, BORDER)
    return y


def _tiles(svg: Svg, context: _Context, y: float) -> float:
    result = context.result
    top = words.top_candidate(result)
    tiles = [
        ("Placement", words.PLACEMENT[result.discordance.state], words.placement_detail(result),
         "semibold"),
        ("Lineage: what stands out", words.lineage_value(result), words.lineage_detail(result),
         "semibold"),
        ("Most expressed program", words.program_value(result), words.program_detail(result),
         "semibold"),
        ("Highest-scoring gene", top.symbol if top else "None",
         f"{words.tpm(top.expression.tpm)} TPM; {words.percentile_phrase(top)}. "
         f"{words.SECTIONS[top.section]}, no. {top.rank} in this report." if top
         else "No displayed gene has a score.", "italic" if top else "semibold"),
    ]
    y += 18
    tile = (CONTENT - 3 * GAP) / 4
    inner = tile - 28
    values = [wrap(value, inner, 20, style) for _, value, _, style in tiles]
    details = [wrap(detail, inner, 12) for _, _, detail, _ in tiles]
    tallest = max(len(v) for v in values)
    height = 30 + 24 * tallest + 10 + 16 * max(len(d) for d in details) + 8
    for i, ((label, value, _, style), lines, detail) in enumerate(
            zip(tiles, values, details, strict=True)):
        x = MARGIN + i * (tile + GAP)
        with svg.panel(x, y, tile, height, label, f"{label}: {value}"):
            svg.rect(x, y, tile, height, "#fff", stroke=BORDER, radius=4)
            svg.rect(x, y, tile, 4, SLATE)
            svg.text(x + 14, y + 24, label.upper(), 10, style="semibold", fill=KICKER)
            svg.lines(x + 14, y + 50, lines, 20, 24, style=style, fill=SLATE)
            svg.lines(x + 14, y + 50 + 24 * tallest - 4, detail, 12, 16, fill=SOFT)
    return y + height


def _summary(svg: Svg, context: _Context, y: float) -> float:
    svg.text(MARGIN, y + 38, "Summary", 17, style="semibold")
    line = y + 38
    for paragraph in words.summary(context.result):
        line = svg.paragraph(MARGIN + 150, line, paragraph, CONTENT - 150, 14, 21) + 5
    line = svg.paragraph(
        MARGIN + 150, line, "RNA levels are a screening signal, not a measure of protein. The "
        f"{words.count(len(context.result.limitations), 'limitation')} of this analysis "
        f"{'is' if len(context.result.limitations) == 1 else 'are'} listed at the end of the report.",
        CONTENT - 150, 13, 19, fill=FAINT)
    cautions = words.cautions(context.result)
    if cautions:
        return _note(svg, line - 4, cautions, "Read with care")
    return line - 12


# ----------------------------------------------------------------------- t-SNE


class _Map:
    """Reference t-SNE coordinates scaled into a square."""

    def __init__(self, reference: Reference, x: float, y: float, size: float, pad: float) -> None:
        xy = np.asarray(reference.model["ref_tsne"], dtype=np.float64)
        low, high = xy.min(axis=0), xy.max(axis=0)
        self.low = low
        self.scale = (size - 2 * pad) / max(float((high - low).max()), 1e-9)
        spare = (size - 2 * pad - (high - low) * self.scale) / 2
        self.offset = np.array([x + pad, y + pad]) + spare
        self.height = float((high - low)[1]) * self.scale
        self.limits = (x + 10, y + 10, x + size - 10, y + size - 10)
        self.points = self(xy)
        self.labels = np.asarray(reference.model["ref_cohort_index"])

    def __call__(self, xy: np.ndarray) -> np.ndarray:
        placed = (np.asarray(xy, dtype=np.float64) - self.low) * self.scale
        placed[..., 1] = self.height - placed[..., 1]
        return placed + self.offset

    def sample(self, xy: Sequence[float]) -> Tuple[float, float]:
        x, y = self(np.asarray(xy))
        left, top, right, bottom = self.limits
        return min(max(float(x), left), right), min(max(float(y), top), bottom)


Box = Tuple[float, float, float, float]


def _free_spot(x: float, y: float, w: float, h: float, taken: List[Box], limits: Box,
               ) -> Tuple[float, float]:
    """The free place nearest to (x, y), a label's center, in rings around it."""
    left, top, right, bottom = limits
    for ring in range(60):
        for step in range(1 if ring == 0 else 16):
            angle = math.pi * step / 8
            cx = min(max(x + 5 * ring * math.cos(angle), left + w / 2), right - w / 2)
            cy = min(max(y + 5 * ring * math.sin(angle), top + h / 2), bottom - h / 2)
            box = (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)
            if all(box[2] <= b[0] or b[2] <= box[0] or box[3] <= b[1] or b[3] <= box[1]
                   for b in taken):
                taken.append(box)
                return cx, cy
    return x, y


def _mark_sample(svg: Svg, at: Tuple[float, float], limits: Box, taken: List[Box]) -> None:
    x, y = at
    svg.diamond(x, y, 9, SAMPLE)
    taken.append((x - 10, y - 10, x + 10, y + 10))
    w = width("This sample", 12, "semibold") + 6
    side = x + 14 + w / 2 if x + 16 + w < limits[2] else x - 14 - w / 2
    lx, ly = _free_spot(side, y, w, 15, taken, limits)
    svg.text(lx, ly + 4, "This sample", 12, style="semibold", fill=SAMPLE, anchor="middle", halo=True)


def _placement(svg: Svg, context: _Context, y: float) -> float:
    result, reference = context.result, context.reference
    placed = result.placement
    y = _heading(
        svg, y, "Section 1", "Where the sample sits among TCGA tumors",
        f"The placement counts the cancer types of the sample's {placed.get('k')} nearest reference "
        "tumors by overall expression. The t-SNE map is only a picture of the same data: distances "
        "on it are distorted, and no result is read from it.")
    y = _votes(svg, context, y)
    if reference is None:
        return _reference_note(svg, context, y + 8, "t-SNE map")
    position = placed.get("tsne")
    size, head = HALF, 34
    height = size + head + 4
    top = y + 8
    second = (f"Declared cohort: {words.declared_short(result)}" if context.declared
              else "The declared cancer type has no cohort")
    for number, x in enumerate((MARGIN, MARGIN + HALF + GAP)):
        title = "All cohorts, by cancer type" if number == 0 else second
        describe = ("t-SNE map of the reference tumors colored and labeled by cohort"
                    if number == 0 else "The same map with the declared cohort highlighted")
        describe += (", this sample marked with a diamond." if position else
                     "; the sample could not be placed.")
        with svg.panel(x, top, HALF, height, title, describe, kind="map" if not number else "declared"):
            svg.rect(x, top, HALF, height, "#fff", stroke=BORDER, radius=4)
            text, font = fit(title, HALF - 28, 14, "semibold")
            svg.text(x + 14, top + 23, text, font, style="semibold")
            chart = _Map(reference, x, top + head - 6, size, 16)
            taken: List[Box] = []
            spot = chart.sample(position) if position else None
            if number == 0:
                _cohort_map(svg, reference, chart, spot, taken)
            else:
                _declared_map(svg, context, chart, spot, taken)
            if spot is None:
                svg.text(x + HALF - 14, top + 23, "Sample not placed", 12, style="semibold",
                         fill=SAMPLE, anchor="end")
    return _cohort_legend(svg, context, top + height + 10)


def _cohort_map(svg: Svg, reference: Reference, chart: _Map, spot, taken: List[Box]) -> None:
    for index, code in enumerate(reference.cohorts):
        svg.dots(chart.points[chart.labels == index], PALETTE[index % len(PALETTE)], 1.5, 0.75,
                 label=f"{code} · {words.cohort_name(code)} (n = {reference.cohort_size([code]):,})")
    if spot is not None:
        _mark_sample(svg, spot, chart.limits, taken)
    for index, code in enumerate(reference.cohorts):
        points = chart.points[chart.labels == index]
        if not len(points):
            continue
        center = np.median(points, axis=0)
        # On a tumor, not between two clusters.
        x, y = points[np.argmin(((points - center) ** 2).sum(axis=1))]
        lx, ly = _free_spot(float(x), float(y), width(code, 11, "semibold") + 4, 13, taken,
                            chart.limits)
        svg.text(lx, ly + 4, code, 11, style="semibold", anchor="middle", halo=True)


def _declared_map(svg: Svg, context: _Context, chart: _Map, spot, taken: List[Box]) -> None:
    cohorts = context.reference.cohorts
    own = np.isin(chart.labels, [i for i, c in enumerate(cohorts) if c in context.declared])
    near = chart.labels == (cohorts.index(context.neighbor) if context.neighbor in cohorts else -1)
    svg.dots(chart.points[~own & ~near], OTHER, 1.5, 0.8)
    svg.dots(chart.points[own], DECLARED, 2.2, 0.85)
    svg.crosses(chart.points[near], NEIGHBOR, 2)
    if spot is not None:
        _mark_sample(svg, spot, chart.limits, taken)


def _votes(svg: Svg, context: _Context, y: float) -> float:
    """The neighbor vote that decides the placement, as labeled bars."""
    result, placed = context.result, context.result.placement
    votes = sorted(result.discordance.vote_fractions.items(), key=lambda v: (-v[1], v[0]))
    shown, rest = votes[:5], votes[5:]
    facts = words.placement_sentence(result)
    distance = placed.get("distance_percentile")
    if distance is not None:
        facts += (f" It lies farther from its neighbors than {words.percent(distance)} of the "
                  "reference tumors lie from theirs.")
    coverage = placed.get("gene_coverage")
    if coverage is not None:
        facts += f" The upload covers {words.percent(coverage)} of the reference genes."
    lines = wrap(facts, HALF - 28, 13)
    rows = [*shown, *([(f"{len(rest)} other cohorts", sum(f for _, f in rest))] if rest else [])]
    height = max(34 + 18 * len(lines), 42 + 20 * max(len(rows), 1)) + 6
    top = y
    with svg.panel(MARGIN, top, CONTENT, height, "Nearest reference tumors",
                   "Share of the nearest reference tumors per cohort"):
        svg.rect(MARGIN, top, CONTENT, height, "#fff", stroke=BORDER, radius=4)
        svg.text(MARGIN + 14, top + 23, f"{words.PLACEMENT[result.discordance.state]} placement", 14,
                 style="semibold")
        svg.lines(MARGIN + 14, top + 44, lines, 13, 18, fill=SOFT)
        x = MARGIN + HALF + GAP
        svg.text(x, top + 23, f"Votes of the {placed.get('k')} nearest tumors", 12, style="semibold")
        if not rows:
            svg.text(x, top + 46, "No vote: the sample could not be placed.", 12, fill=SOFT)
        for i, (code, fraction) in enumerate(rows):
            line = top + 45 + 20 * i
            agrees = code in result.declared_cancer.concordant_cohorts
            name = words.cohort(code) + (" – declared type" if agrees else "")
            text, size = fit(name, 290, 12, "semibold" if agrees else "regular", 9)
            svg.text(x, line, text, size, style="semibold" if agrees else "regular")
            svg.rect(x + 300, line - 10, 200, 12, "#f1f1f3")
            color = DECLARED if agrees else NEIGHBOR if code == context.neighbor else POOLED
            svg.rect(x + 300, line - 10, 200 * min(1.0, fraction), 12, color)
            svg.text(x + HALF - 14, line, words.percent(fraction), 12, style="semibold", anchor="end")
    return top + height


def _cohort_legend(svg: Svg, context: _Context, y: float) -> float:
    reference = context.reference
    columns = 4
    rows = math.ceil(len(reference.cohorts) / columns)
    cell = CONTENT / columns
    height = 34 + 17 * rows + 26
    with svg.panel(MARGIN, y, CONTENT, height, "Map legend", "Colors and codes of the cohorts"):
        svg.rect(MARGIN, y, CONTENT, height, "#fff", stroke=BORDER, radius=4)
        line = y + 20
        svg.diamond(MARGIN + 20, line - 4, 6, SAMPLE)
        svg.text(MARGIN + 32, line, "This sample", 11, style="semibold", fill=SAMPLE)
        x = MARGIN + 130
        svg.text(x, line, "Right-hand map:", 11, fill=FAINT)
        x += 100
        for color, label, cross in (
            (DECLARED, "declared cohort", False),
            *(((NEIGHBOR, f"{context.neighbor}, most of the neighbors", True),)
              if context.neighbor else ()),
            (OTHER, "other cohorts", False),
        ):
            (svg.crosses if cross else svg.dots)([(x, line - 4)], color, 3.5)
            svg.text(x + 10, line, label, 11, fill=SOFT)
            x += 10 + width(label, 11) + 22
        for index, code in enumerate(reference.cohorts):
            x = MARGIN + 14 + (index // rows) * cell
            line = y + 42 + 17 * (index % rows)
            svg.dots([(x + 4, line - 4)], PALETTE[index % len(PALETTE)], 4)
            svg.text(x + 13, line, code, 10, style="semibold")
            label = f"{words.cohort_name(code)} ({reference.cohort_size([code]):,})"
            text, size = fit(label, cell - 90, 10)
            svg.text(x + 74, line, text, size, fill=SOFT)
        svg.text(MARGIN + 14, y + height - 12, "In parentheses: number of reference tumors. Colors "
                 "repeat similar shades, so each cohort's code is also written on the left-hand map.",
                 10.5, fill=FAINT)
    return y + height


# ----------------------------------------------------------------- gene panels


def _spread(values: np.ndarray, limit: int) -> List[float]:
    """At most ``limit`` values, evenly picked over their stored (random) order."""
    if len(values) > limit:
        values = values[np.linspace(0, len(values) - 1, limit).astype(int)]
    return [float(v) for v in values]


def _distribution(context: _Context, gene: str, row: _Row) -> _Row:
    """Fill in what the bundle knows about ``gene`` in the row's cohorts."""
    reference = context.reference
    if reference is None or gene not in reference.gene_index:
        return row
    cohorts = [c for c in row.cohorts if reference.has_cohort(c)]
    if not cohorts:
        return row
    total = reference.cohort_size(cohorts)
    row.n = total
    row.box = reference.quantiles(gene, cohorts, BOX_QUANTILES)
    for code in cohorts:
        values = reference.samples(gene, code)
        if values is not None:
            # Each cohort in proportion to its size, like the box.
            share = max(1, round(MAX_DOTS * reference.cohort_size([code]) / total))
            row.dots += _spread(values, share)
    return row


def _gene_rows(context: _Context, candidate: Candidate) -> List[_Row]:
    gene = candidate.expression
    plan = []
    if context.declared:
        plan.append((_Style(words.declared_short(context.result), DECLARED, DECLARED_BOX),
                     context.declared, gene.declared))
    if context.neighbor:
        plan.append((_Style(f"{context.neighbor} (nearest)", NEIGHBOR, NEIGHBOR_BOX),
                     [context.neighbor], gene.neighbor_cohort))
    everything = context.reference.cohorts if context.reference else []
    plan.append((_Style("All cohorts", POOLED, POOLED_BOX), everything, gene.all_cohorts))
    return [_distribution(context, gene.symbol,
                          _Row(style, cohorts, found, found.n_samples if found else None))
            for style, cohorts, found in plan]


def _scale(values: Sequence[float], left: float, size: float) -> Tuple[Callable[[float], float], float]:
    top = max([_x(10), *values]) * 1.04
    return (lambda value: left + size * min(max(value, 0.0), top) / top), top


def _strip(svg: Svg, row: _Row, scale: Callable[[float], float], y: float, half: float) -> None:
    """Points and box (5, 25, 50, 75 and 95%) of one distribution around ``y``."""
    if row.dots:
        ordered = sorted(row.dots)
        # Golden-ratio steps spread neighbors vertically, the same way every time.
        svg.dots([(scale(v), y + half * 1.7 * ((i * 0.618034) % 1 - 0.5))
                  for i, v in enumerate(ordered)], row.style.dots, 1.2, 0.45)
    if row.box:
        low, q1, median, q3, high = (scale(v) for v in row.box)
        svg.line(low, y, high, y, SOFT)
        for end in (low, high):
            svg.line(end, y - half / 2, end, y + half / 2, SOFT)
        svg.rect(q1, y - half, max(q3 - q1, 1), 2 * half, row.style.box, stroke=SOFT, opacity=0.55,
                 stroke_width=0.8)
        svg.line(median, y - half, median, y + half, INK, 2)


CARD_HEAD, ROW, CARD_AXIS, CARD_FOOT, CARD_LINK = 58, 36, 22, 22, 15


def _card_links(context: _Context, candidate: Candidate) -> List[str]:
    return [line for link in words.lineage_links(candidate, context.result)
            for line in wrap(link, HALF - 28, 11)]


def _only_quantiles(rows: Sequence[_Row]) -> bool:
    return any(row.box for row in rows) and not any(row.dots for row in rows)


def _card_height(context: _Context, rows: Sequence[_Row], candidate: Candidate) -> float:
    notes = candidate.low or candidate.expression.status != "measured" or _only_quantiles(rows)
    links = len(_card_links(context, candidate))
    return (CARD_HEAD + ROW * len(rows) + CARD_AXIS + (CARD_LINK * links + 4 if links else 0)
            + (CARD_FOOT if notes else 0))


def _gene_card(svg: Svg, context: _Context, candidate: Candidate, rows: List[_Row], x: float,
               y: float, height: float) -> None:
    gene = candidate.expression
    measured = gene.status == "measured"
    kicker = f"{words.SECTIONS[candidate.section]} · no. {candidate.rank}"
    state = (f"{words.tpm(gene.tpm)} TPM, {words.percentile_phrase(candidate)}" if measured
             else words.ABSENT[gene.status])
    links = words.lineage_links(candidate, context.result)
    hint = " · ".join(
        f"{r.style.label}: percentile {words.percentile(r.comparison)}, z {words.signed(r.comparison.z)}"
        for r in rows if r.comparison)
    with svg.panel(x, y, HALF, height, candidate.symbol, ". ".join([kicker, state, *links]) + ".",
                   kind="gene", data=hint):
        svg.rect(x, y, HALF, height, "#fff", stroke=BORDER, radius=4)
        svg.text(x + 14, y + 20, kicker.upper(), 10, style="semibold", fill=KICKER)
        right = x + HALF - 14
        value = f"{words.tpm(gene.tpm)} TPM" if measured else words.ABSENT[gene.status]
        # A symbol is never shortened: it gets the room the value leaves, and shrinks.
        room = HALF - 28 - width(value, 16, "semibold") - 16
        svg.text(x + 14, y + 44, candidate.symbol, shrink(candidate.symbol, room, 22, "italic"),
                 style="italic")
        svg.text(right, y + 44, value, 16, style="semibold", anchor="end",
                 fill=SAMPLE if measured else FAINT)
        tier, tier_size = fit(words.TIERS[candidate.tier], 290, 11)
        svg.text(right, y + 20, tier, tier_size, fill=SOFT, anchor="end")

        left, plot = x + 132, HALF - 132 - 138
        values = [v for row in rows for v in (*(row.box or ()), *row.dots)]
        if gene.x is not None:
            values.append(gene.x)
        scale, limit = _scale(values, left, plot)
        top, bottom = y + CARD_HEAD, y + CARD_HEAD + ROW * len(rows)
        drawn = any(row.box for row in rows)
        if drawn:
            _axis(svg, scale, limit, top, bottom)
        elif measured:
            for mark in (0, 25, 50, 75, 100):
                at = left + plot * mark / 100
                svg.line(at, top, at, bottom)
                svg.text(at, bottom + 13, mark, 10, fill=FAINT, anchor="middle")
            svg.text(left - 10, bottom + 13, "Percentile", 10, fill=FAINT, anchor="end")
        for i, row in enumerate(rows):
            center = top + ROW * (i + 0.5)
            label, label_size = fit(row.style.label, 108, 12, "semibold", 8)
            svg.text(x + 14, center, label, label_size, style="semibold")
            if row.n:
                svg.text(x + 14, center + 13, f"n = {row.n:,}", 10, fill=FAINT)
            _strip(svg, row, scale, center, 9)
            if row.comparison is None:
                svg.text(right, center + 4, "No value" if not measured else "–", 11, fill=FAINT,
                         anchor="end")
                continue
            svg.text(right, center, f"Percentile {words.percentile(row.comparison)}", 12,
                     style="semibold", anchor="end")
            svg.text(right, center + 13, f"z {words.signed(row.comparison.z)}", 11, fill=SOFT,
                     anchor="end")
            if not row.box:  # no bundle: the stored percentile on a plain scale
                svg.line(left, center, left + plot, center, SOFT)
                svg.diamond(left + plot * row.comparison.percentile / 100, center, 6, SAMPLE)
        if drawn and gene.x is not None:
            svg.line(scale(gene.x), top, scale(gene.x), bottom, SAMPLE, 1.5)
            for i in range(len(rows)):
                svg.diamond(scale(gene.x), top + ROW * (i + 0.5), 6, SAMPLE)
        foot = bottom + 32
        if links:
            foot = svg.lines(x + 14, foot, _card_links(context, candidate), 11, CARD_LINK,
                             fill=SOFT) + 4
        if candidate.low:
            low = words.low_note(candidate, context.result)
            w = width(low, 11, "semibold") + 14
            svg.rect(x + 14, foot - 12, w, 17, CAUTION_FILL, stroke=CAUTION, radius=3)
            svg.text(x + 21, foot, low, 11, style="semibold", fill=CAUTION)
        elif not measured:
            svg.text(x + 14, foot, "Shown without a value; not counted as zero.", 11, fill=SOFT)
        if _only_quantiles(rows):
            svg.text(right, foot, "Box from stored quantiles; no individual tumors for this gene", 10,
                     fill=FAINT, anchor="end")


def _axis(svg: Svg, scale: Callable[[float], float], limit: float, top: float, bottom: float,
          ) -> None:
    last = -100.0
    for value in TPM_TICKS:
        if _x(value) > limit:
            break
        at = scale(_x(value))
        svg.line(at, top, at, bottom)
        if at - last >= 16:
            svg.text(at, bottom + 13, _tick(value), 10, fill=FAINT, anchor="middle")
            last = at
    svg.text(scale(0) - 10, bottom + 13, "TPM", 10, fill=FAINT, anchor="end")


def _genes(svg: Svg, context: _Context, y: float) -> float:
    result = context.result
    shown = [c for c in result.candidates if c.section is not None]
    y = _heading(
        svg, y, f"Section 2 · {words.count(len(shown), 'gene')}", "Expression of ADC target genes",
        "Each row compares the sample (diamond) with one group of tumors. Percentile: the share of "
        "those tumors below the sample. z: distance from their median in robust standard deviations. "
        "The TPM scale is logarithmic.")
    if not shown:
        svg.text(MARGIN, y + 8, "No gene met the conditions for display.", 13, fill=SOFT)
        return y + 18
    if context.reference is None:
        y = _reference_note(svg, context, y, "Expression distributions") + 8
    else:
        y = _distribution_legend(svg, context, y)
    for section, name in words.SECTIONS.items():
        genes = [c for c in shown if c.section == section]
        if not genes:
            continue
        svg.text(MARGIN, y + 18, f"{name}s", 15, style="semibold")
        svg.text(MARGIN + width(f"{name}s", 15, "semibold") + 12, y + 18,
                 words.SECTION_NOTES[section], 12, fill=FAINT)
        y += 30
        for start in range(0, len(genes), 2):
            pair = [(c, _gene_rows(context, c)) for c in genes[start:start + 2]]
            height = max(_card_height(context, rows, c) for c, rows in pair)
            for i, (candidate, rows) in enumerate(pair):
                _gene_card(svg, context, candidate, rows, MARGIN + i * (HALF + GAP), y, height)
            y += height + 12
    return y - 8


def _distribution_legend(svg: Svg, context: _Context, y: float) -> float:
    svg.diamond(MARGIN + 8, y + 4, 6, SAMPLE)
    svg.text(MARGIN + 20, y + 8, "This sample", 11, style="semibold", fill=SAMPLE)
    x = MARGIN + 110
    row = _Row(_Style("", POOLED, POOLED_BOX), [], None, None, [0, 1.5, 2.5, 3.5, 5.5])
    _strip(svg, row, lambda v: x + 12 * v, y + 4, 7)
    svg.text(x + 78, y + 8, "Middle half of the tumors, median, and 5th to 95th percentile", 11,
             fill=SOFT)
    x += 440
    svg.dots([(x, y + 2), (x + 6, y + 6), (x + 12, y + 3)], POOLED, 1.6, 0.7)
    svg.text(x + 22, y + 8, "Individual tumors (a random selection of large groups)", 11, fill=SOFT)
    return y + 20


# --------------------------------------------------------------------- lineage

MARKER_ROW = 21


def _marker_rows(context: _Context, group: LineageGroupScore) -> List[Tuple]:
    """(marker, distribution, the sample's x). The result keeps a marker's z but
    not its x, so x is z mapped back with the median and MAD it was made with."""
    declared = context.result.lineage.z_reference == "declared"
    cohorts = context.declared if declared else (
        context.reference.cohorts if context.reference else [])
    style = _Style("", DECLARED, DECLARED_BOX) if declared else _Style("", POOLED, POOLED_BOX)
    config = context.result.config
    rows = []
    for marker in group.markers:
        row = _distribution(context, marker.symbol, _Row(style, cohorts, None, None))
        x = None
        if row.box and marker.z is not None:
            median, mad = context.reference.median_mad(marker.symbol, cohorts)
            x = median + marker.z * max(config["mad_scale"] * mad, config["z_scale_floor"])
        rows.append((marker, row, x))
    return rows


def _support(marker, config: Dict) -> str:
    if marker.z is None:
        return ""
    z = marker.z if marker.direction == "high" else -marker.z
    if z >= config["marker_strong_support_z"]:
        return "strong"
    return "yes" if z >= config["marker_support_z"] else "no"


def _group_lines(context: _Context, group: LineageGroupScore) -> Dict[str, List[str]]:
    result, limit = context.result, HALF - 28
    expressed = next((g for g in result.expressed_program.groups if g.name == group.name), None)
    against = (words.declared_short(result) if result.lineage.z_reference == "declared"
               else "all cohorts")
    scores = f"Score {words.score(group.score)} against {against}"
    if expressed is not None and result.lineage.z_reference == "declared":
        scores += f"; {words.score(expressed.score)} against all cohorts"
    counts = (f"{group.n_supporting} of {group.n_measured} measured markers support it "
              f"({group.n_strongly_supporting} strongly)")
    absent = [m.symbol for m in group.markers if m.status != "measured"]
    counts += f"; {len(absent)} not measured." if absent else "; all were measured."
    lines = [*wrap(f"{scores}.", limit, 12, "semibold")]
    details = wrap(counts, limit, 12)
    if not group.callable:
        details += wrap("Too few measured markers to assess: this score decides nothing.", limit, 12)
    if group.near_threshold:
        details += wrap("Close to the cutoff for calling a program: read with care.", limit, 12)
    skipped = list(dict.fromkeys(s.marker.raw for s in group.skipped_markers))
    other = wrap("Named for this program but not scored as a gene: " + "; ".join(skipped) + ".",
                 limit, 11) if skipped else []
    return {"name": wrap(group.name, limit - 120, 15, "semibold"), "scores": lines,
            "details": details, "skipped": other}


def _group_height(group: LineageGroupScore, lines: Dict[str, List[str]]) -> float:
    return (16 + 19 * len(lines["name"]) + 17 * len(lines["scores"]) + 16 * len(lines["details"])
            + 20 + MARKER_ROW * len(group.markers) + 22 + 14 * len(lines["skipped"]) + 8)


def _group_state(result: AnalysisResult, group: LineageGroupScore) -> Tuple[str, str]:
    call = result.lineage
    if call.call == group.name:
        return "STANDS OUT", SAMPLE
    if not group.callable:
        return "NOT ASSESSED", FAINT
    if call.call and call.runner_up == group.name:
        return "RUNNER-UP", KICKER
    return "", FAINT


def _group_card(svg: Svg, context: _Context, group: LineageGroupScore,
                lines: Dict[str, List[str]], x: float, y: float) -> None:
    height = _group_height(group, lines)
    result = context.result
    state, color = _group_state(result, group)
    with svg.panel(x, y, HALF, height, group.name,
                   " ".join(lines["scores"] + lines["details"]) + (f" {state.title()}." if state else "")):
        svg.rect(x, y, HALF, height, "#fff", stroke=color if state == "STANDS OUT" else BORDER,
                 radius=4, stroke_width=1.6 if state == "STANDS OUT" else 1)
        if state:
            svg.text(x + HALF - 14, y + 24, state, 10.5, style="semibold", fill=color, anchor="end")
        line = svg.lines(x + 14, y + 26, lines["name"], 15, 19, style="semibold")
        line = svg.lines(x + 14, line, lines["scores"], 12, 17, style="semibold", fill=SOFT)
        line = svg.lines(x + 14, line, lines["details"], 12, 16, fill=SOFT)
        # The symbol column grows for long symbols (up to 150), and they shrink beyond.
        column = min(max([74.0, *(width(m.symbol, 12, "italic") for m in group.markers)]), 150.0)
        widen = column - 74
        right, left = x + HALF - 14, x + 158 + widen
        plot = HALF - 158 - 112 - widen
        rows = _marker_rows(context, group)
        drawn = any(row.box for _, row, _ in rows)
        svg.text(x + 14, line + 4, "Gene", 10, fill=FAINT)
        svg.text(x + 92 + widen, line + 4, "Expected", 10, fill=FAINT)
        svg.text(right - 56, line + 4, "z", 10, fill=FAINT, anchor="end")
        svg.text(right, line + 4, "Supports", 10, fill=FAINT, anchor="end")
        top = line + 12
        bottom = top + MARKER_ROW * len(rows)
        values = [v for _, row, at in rows for v in (*(row.box or ()), *row.dots,
                                                      *([at] if at is not None else []))]
        scale, limit = _scale(values, left, plot)
        if drawn:
            _axis(svg, scale, limit, top, bottom)
        for i, (marker, row, at) in enumerate(rows):
            center = top + MARKER_ROW * (i + 0.5)
            svg.text(x + 14, center + 4, marker.symbol,
                     shrink(marker.symbol, column, 12, "italic"), style="italic")
            svg.text(x + 92 + widen, center + 4, "↑ high" if marker.direction == "high" else "↓ low",
                     11, fill=SOFT)
            if drawn:
                svg.line(left, center, left + plot, center, GRID)
            _strip(svg, row, scale, center, 6)
            if at is not None:
                svg.diamond(scale(at), center, 5.5, SAMPLE)
            if marker.z is None:
                svg.text(right, center + 4, "not measured" if marker.status == "missing"
                         else "no reference", 11, fill=FAINT, anchor="end")
                continue
            support = _support(marker, result.config)
            bold = "regular" if support == "no" else "semibold"
            svg.text(right - 56, center + 4, words.signed(marker.z), 11, style=bold, anchor="end")
            svg.text(right, center + 4, support, 11, style=bold, anchor="end",
                     fill=FAINT if support == "no" else INK)
        svg.lines(x + 14, bottom + 30, lines["skipped"], 11, 14, fill=FAINT)


def _lineage(svg: Svg, context: _Context, y: float) -> float:
    result = context.result
    config = result.config
    against = words.lineage_reference(result)
    y = _heading(
        svg, y, "Section 3", "Lineage markers",
        "Each program is a set of genes expected to be high or low. Its score is the average z of its "
        f"measured markers in the expected direction, each counted up to {config['marker_z_cap']:g}, "
        f"against {against}. A marker supports the "
        f"program from z {config['marker_support_z']:g} in that direction, strongly from "
        f"{config['marker_strong_support_z']:g}. This is evidence from markers, not a diagnosis.")
    y = svg.paragraph(MARGIN, y + 4, words.lineage_sentence(result), CONTENT, 14, 20)
    y = svg.paragraph(MARGIN, y, words.program_sentence(result), CONTENT, 14, 20)
    groups = result.lineage.groups
    if not groups:
        return y - 10
    if context.reference is None:
        y = _reference_note(svg, context, y - 6, "Marker distributions") + 12
    # Two columns, each group under the shorter one: best score first, top left.
    columns = [y, y]
    for group in groups:
        lines = _group_lines(context, group)
        side = 0 if columns[0] <= columns[1] else 1
        _group_card(svg, context, group, lines, MARGIN + side * (HALF + GAP), columns[side])
        columns[side] += _group_height(group, lines) + 12
    return max(columns) - 8


# ----------------------------------------------------------------------- table

COLUMNS = (
    ("No.", 32), ("Gene", 92), ("Group", 76), ("TPM", 66), ("Percentile", 92), ("o", 36), ("a", 36),
    ("l", 36), ("e", 36), ("S", 44), ("ADCs against this gene", 262),
    ("Other drugs (not ADCs)", 136), ("Why it is listed", 216),
)
WIDEST_GENE = 232


def _columns(shown: Sequence[Candidate]) -> List[Tuple[str, float]]:
    """COLUMNS, with the gene column wide enough for the longest symbol (up to
    WIDEST_GENE; beyond, the symbol shrinks). The room comes from the two widest."""
    need = max([width(c.symbol, 11, "italic") + 10 for c in shown], default=0)
    extra = min(max(need - dict(COLUMNS)["Gene"], 0), WIDEST_GENE - dict(COLUMNS)["Gene"])
    give = {"Gene": extra, "ADCs against this gene": -0.6 * extra, "Why it is listed": -0.4 * extra}
    return [(label, w + give.get(label, 0)) for label, w in COLUMNS]


def _cells(context: _Context, candidate: Candidate) -> List[List[Tuple[str, str]]]:
    """Per column, (text, style) lines before wrapping."""
    gene = candidate.expression

    def part(value: Optional[float]) -> List[Tuple[str, str]]:
        return [("–" if value is None else f"{value:.2f}", "regular")]

    adcs = [(words.TIERS[candidate.tier], "semibold")]
    adcs += [(line, "regular") for line in words.programs(candidate.adcs)]
    if candidate.approval_conditions:
        adcs.append(("Approval condition: " + "; ".join(candidate.approval_conditions), "semibold"))
    others = words.programs(candidate.other_modalities, modality=True) or ["None listed"]
    percentile = (f"{words.percentile(gene.declared)} | {words.percentile(gene.all_cohorts)}"
                  if gene.status == "measured" else "–")
    return [
        [(str(candidate.rank), "semibold")],
        [(candidate.symbol, "italic"), *([("Low", "semibold")] if candidate.low else [])],
        [(words.SECTIONS[candidate.section], "regular")],
        [(words.tpm(gene.tpm) if gene.status == "measured"
           else words.ABSENT_SHORT[gene.status], "regular")],
        [(percentile, "regular")],
        part(candidate.o), part(candidate.a), part(candidate.l), part(candidate.e),
        [("–" if candidate.s is None else f"{candidate.s:.2f}", "semibold")],
        adcs,
        [(line, "regular") for line in others],
        [(candidate.reason.replace(">=", "≥"), "regular"),
         *((link, "semibold") for link in words.lineage_links(candidate, context.result))],
    ]


def _table(svg: Svg, context: _Context, y: float) -> float:
    shown = [c for c in context.result.candidates if c.section is not None]
    weights = context.result.config["weights"]
    formula = (f"S = e × ({weights['outlier']:g} o + {weights['actionability']:g} a + "
               f"{weights['lineage']:g} l)")
    y = _heading(
        svg, y, "Section 4", "Top targets",
        f"The order within each group follows the score S, from 0 to 1: {formula}. o: how unusually "
        f"high the gene is. a: how far its ADCs have come. l: {words.lineage_credit(context.result)}. "
        "e: whether it is expressed at all. Percentile: declared cohort | all cohorts. \u201cApproved\u201d "
        "before a drug name means approved for some use, not necessarily for this cancer type.")
    if not shown:
        svg.text(MARGIN, y + 8, "No gene met the conditions for display.", 13, fill=SOFT)
        return y + 18
    size, leading, pad = 11, 15, 5
    columns = _columns(shown)
    top = y
    rows = []
    for candidate in shown:
        # The symbol stays whole on one line, shrunk if need be; the rest wraps.
        wrapped = [[piece for text, style in cell for piece in (
                        [(text, style, shrink(text, w - 2 * pad, size, style))]
                        if column == "Gene" and text == candidate.symbol else
                        [(line, style, size) for line in wrap(text, w - 2 * pad, size, style)])]
                   for cell, (column, w) in zip(_cells(context, candidate), columns, strict=True)]
        rows.append((wrapped, 14 + leading * max(len(cell) for cell in wrapped)))
    height = 28 + sum(h for _, h in rows)
    cells = [[" · ".join(text for text, _ in cell) for cell in _cells(context, c)] for c in shown]
    with svg.panel(MARGIN, top, CONTENT, height, "Top targets",
                   "Displayed genes with their scores, ADCs and the reason for listing them",
                   kind="targets", data=json.dumps([[name for name, _ in columns], *cells])):
        svg.rect(MARGIN, top, CONTENT, 28, "#eef2f6")
        x = MARGIN
        for label, w in columns:
            svg.text(x + pad, top + 18, label, 10.5, style="semibold", fill=SLATE)
            x += w
        y = top + 28
        for wrapped, row_height in rows:
            x = MARGIN
            for cell, (_, w) in zip(wrapped, columns, strict=True):
                for i, (line, style, line_size) in enumerate(cell):
                    svg.text(x + pad, y + 17 + i * leading, line, line_size, style=style,
                             fill=CAUTION if line == "Low" else INK)
                x += w
            y += row_height
            svg.line(MARGIN, y, MARGIN + CONTENT, y, BORDER)
    return y


# --------------------------------------------------------------------- methods


def _methods(svg: Svg, context: _Context, y: float) -> float:
    result = context.result
    config, versions = result.config, result.versions
    weights, tiers = config["weights"], config["tier_weights"]
    methods = [
        "Reference: TCGA tumors with gene-level RSEM TPM from one uniform re-analysis (UCSC Xena Toil). "
        "They are mostly frozen tissue processed with a different pipeline than FFPE clinical RNA, so "
        "some differences reflect the method and not the tumor.",
        "That source lacks many TCGA colorectal and endometrial tumors, so comparisons with those "
        "two cohorts rest on fewer samples than TCGA holds.",
        "Percentiles and medians across several cohorts are approximate; large cohorts weigh more.",
        "Lineage scores, their cutoffs and the ranking weights have not been calibrated against "
        "samples with known answers.",
        f"Weights: unusual expression {weights['outlier']:g}, ADC status {weights['actionability']:g}, "
        f"lineage {weights['lineage']:g}. ADC status counts "
        + ", ".join(f"{tiers[tier.value]:g} ({words.TIERS[tier].removeprefix('ADC ').lower()})"
                    for tier in words.TIERS if tier.value in tiers).replace("no adc", "no ADC")
        + f". Lineage counts {words.lineage_credit(result)}; a runner-up needs a score above 0. "
        f"Expression counts half at {config['expression_midpoint_tpm']:g} TPM.",
        "ADC and drug status come from the curated knowledge base named below and may be out of date.",
    ]
    sources = [
        f"Reference data {versions.bundle_id}",
        f"Method version {versions.config_version}; result format {result.schema_version}",
        f"Knowledge base {versions.knowledge_base_version}, {versions.knowledge_base_sha256}",
        f"Expression table {versions.input_normalized_sha256}",
        f"Report of run {context.sample.run_id}",
    ]
    y = _heading(svg, y, "Section 5", "Methods and limitations",
                 "How the numbers were made, and what they can't show.")
    columns = []
    for i, (title, items, size) in enumerate(
            (("Methods", methods, 12), ("Limitations", result.limitations, 12))):
        x = MARGIN + i * (HALF + GAP)
        svg.text(x, y + 12, title, 15, style="semibold")
        line = y + 34
        for item in items:
            svg.text(x, line, "•", size, fill=KICKER)
            line = svg.paragraph(x + 14, line, item, HALF - 14, size, 17, fill=SOFT) + 4
        columns.append(line)
    y = max(columns) + 4
    svg.text(MARGIN, y, "Versions and checksums", 12, style="semibold")
    y += 17
    for item in sources:
        y = svg.paragraph(MARGIN, y, item, CONTENT, 10.5, 15, fill=FAINT)
    svg.line(MARGIN, y, WIDTH - MARGIN, y, SLATE, 2)
    svg.text(MARGIN, y + 20, "RNA sample report", 11, fill=FAINT)
    svg.text(WIDTH - MARGIN, y + 20, "Research use only. Not for clinical decision-making.", 11,
             style="semibold", fill=FAINT, anchor="end")
    return y + 40


# Top to bottom. Each draws from ``y`` and returns where it ended. A DNA/IMPACT
# section belongs between ``_table`` and ``_methods``: add its data to ``SampleInfo``
# (or a new argument of ``render_svg``) and return ``y`` unchanged without any.
SECTIONS = (_header, _tiles, _summary, _placement, _genes, _lineage, _table, _methods)



def _appendix(svg: Svg, y: float, extras: Sequence[dict]) -> float:
    y = _heading(svg, y, "Appendix", "Curator-added genes",
                 "Saved separately by the curator. These selections do not affect target ranking. "
                 "Diamonds mark this sample on a logarithmic TPM scale. TPM is renormalized over "
                 "reference genes unless marked as uploaded TPM.")
    for gene in extras:
        if gene["status"] == "missing":
            title = f"{gene['symbol']} · not measured in sample"
        else:
            title = f"{gene['symbol']} · {gene['tpm']} TPM · {gene['adc']}"
            if gene["status"] == "not_in_reference":
                title += " · Uploaded TPM only (outside reference)"
        text, size = fit(title, CONTENT - 30, 15, "semibold")
        svg.text(MARGIN + 10, y + 20, text, size, style="semibold")
        y += 38
        for row in gene["rows"]:
            label = f"{row['label']} (n = {row['n']:,})"
            text, size = fit(label, 245, 12)
            svg.text(MARGIN + 10, y + 12, text, size)
            scale, limit = _scale([*row["box"], *row["dots"], gene["x"]], MARGIN + 280, 540)
            _axis(svg, scale, limit, y - 6, y + 20)
            _strip(svg, _Row(_Style("", POOLED, POOLED_BOX), [], None, row["n"],
                             row["box"], row["dots"]), scale, y + 7, 8)
            svg.diamond(scale(gene["x"]), y + 7, 6, SAMPLE)
            svg.text(WIDTH - MARGIN - 10, y + 12,
                     f"Percentile {row['percentile']} · z {row['z']}", 12, anchor="end")
            y += 44
        svg.line(MARGIN, y, WIDTH - MARGIN, y, BORDER)
        y += 12
    return y + 20
