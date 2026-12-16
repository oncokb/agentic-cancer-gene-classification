"""The RNA sample report: what it says, how it is laid out, and its PDF/PNG."""

from __future__ import annotations

import re
import shutil
import struct
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass

import pytest

from src.expression_context.sample_report import build, convert, svg, words
from src.expression_context.sample_report.build import render_svg
from src.expression_context.sample_report.convert import ConversionFailed, Limiter, ReportBusy
from tests.expression_context_analysis_helpers import sample
from tests.expression_context_report_helpers import (
    INFO,
    RUN_ID,
    SAMPLE_ID,
    analyze,
    bundle,
    cases,
)

pytestmark = pytest.mark.no_real_redis
NS = "{http://www.w3.org/2000/svg}"
CASES = ("concordant", "discordant", "typical", "ambiguous", "insufficient_coverage",
         "missing_genes", "no_cohort", "uncovered_cancer", "mismatched_bundle", "crowded")


def draw(name):
    return render_svg(*cases()[name])


def tree(report):
    return ET.fromstring(report.svg)


def visible(report) -> str:
    return "\n".join(t.text for t in tree(report).iter(f"{NS}text"))


def panel_text(report, title) -> str:
    panel = next(g for g in tree(report).iter(f"{NS}g") if g.findtext(f"{NS}title") == title)
    return " ".join(" ".join(t.text for t in panel.iter(f"{NS}text")).split())


def flat(report) -> str:
    """The visible text with line breaks undone."""
    return " ".join(visible(report).split())


# ------------------------------------------------------------------ layout


@dataclass
class Box:
    left: float
    top: float
    right: float
    bottom: float
    what: str

    def inside(self, other, slack=0.6):
        return (self.left >= other.left - slack and self.right <= other.right + slack
                and self.top >= other.top - slack and self.bottom <= other.bottom + slack)

    def overlaps(self, other, slack=0.6):
        return (min(self.right, other.right) - max(self.left, other.left) > slack
                and min(self.bottom, other.bottom) - max(self.top, other.top) > slack)


def text_box(node) -> Box:
    size = float(node.get("font-size"))
    style = ("italic" if node.get("font-style") else "semibold" if node.get("font-weight")
             else "regular")
    x, y = float(node.get("x")), float(node.get("y"))
    w = svg.width(node.text, size, style) / svg.SLACK
    left = {None: x, "middle": x - w / 2, "end": x - w}[node.get("text-anchor")]
    # Ascent of capitals and a little of the descent: what would visibly touch.
    return Box(left, y - 0.73 * size, left + w, y + 0.12 * size, node.text)


@pytest.mark.parametrize("name", CASES)
def test_text_stays_in_its_panel_and_never_overlaps(name):
    report = draw(name)
    root = tree(report)
    page = Box(build.MARGIN, 0, build.WIDTH - build.MARGIN, report.height, "page")
    panels, loose, everything = [], [], []
    for node in root:
        boxes = [text_box(t) for t in node.iter(f"{NS}text")]
        everything += boxes
        if node.get("data-box"):
            x, y, w, h = map(float, node.get("data-box").split())
            panel = Box(x, y, x + w, y + h, node.find(f"{NS}title").text)
            panels.append(panel)
            assert panel.inside(page), panel
            for box in boxes:
                assert box.inside(panel), (box, panel)
        else:
            loose += boxes
    for box in loose:
        assert box.inside(page), box
        assert not [p for p in panels if box.overlaps(p)], box
    for items in (panels, everything):
        items.sort(key=lambda b: b.top)
        for i, box in enumerate(items):
            for other in items[i + 1:]:
                if other.top >= box.bottom:
                    break
                assert not box.overlaps(other), (box, other)


@pytest.mark.parametrize("name", CASES)
def test_shapes_stay_on_the_page(name):
    report = draw(name)
    for path in tree(report).iter(f"{NS}path"):
        for x, y in re.findall(r"M(-?[\d.]+) (-?[\d.]+)", path.get("d")):
            assert build.MARGIN - 1 <= float(x) <= build.WIDTH - build.MARGIN + 1
            assert 0 <= float(y) <= report.height


# ----------------------------------------------------------------- document


@pytest.mark.parametrize("name", CASES)
def test_document_is_deterministic_self_contained_and_accessible(name):
    report = draw(name)
    assert report.svg == draw(name).svg
    assert len(report.svg) < 2_000_000
    root = tree(report)
    allowed = {"svg", "title", "desc", "style", "g", "rect", "path", "text"}
    assert {node.tag.removeprefix(NS) for node in root.iter()} <= allowed
    for node in root.iter():
        for key, value in node.attrib.items():
            assert not key.startswith("on") and "href" not in key and key != "style"
            assert "url(" not in value and "//" not in value
    style = root.find(f"{NS}style").text
    assert not re.search(r"url\((?!data:font/woff2;base64,)", style) and "@import" not in style
    ids = [node.get("id") for node in root.iter() if node.get("id")]
    assert len(ids) == len(set(ids))
    for node in root.iter():
        if node.get("aria-labelledby"):
            for target in node.get("aria-labelledby").split():
                assert target in ids
                assert next(n for n in root.iter() if n.get("id") == target).text


def test_the_document_title_does_not_name_the_sample():
    assert SAMPLE_ID not in tree(draw("concordant")).find(f"{NS}title").text


def test_hostile_strings_stay_text():
    evil = '"><script>alert(1)</script><image href="http://x.example/"/>&xxe;\x00\x1b]]>‮漢'
    result, _, reference = cases()["concordant"]
    result = result.model_copy(deep=True)
    result.warnings = [evil]
    result.candidates[0].symbol = evil
    result.candidates[0].adcs[0].name = evil
    result.lineage.groups[0].name = evil
    result.declared_cancer.cancer_type_name = evil
    info = build.SampleInfo(run_id=RUN_ID, sample_id=evil, assay=evil)
    report = render_svg(result, info, reference)
    root = tree(report)
    assert not [n for n in root.iter() if n.tag in (f"{NS}script", f"{NS}image")]
    assert b"<script" not in report.svg and b"\x00" not in report.svg
    assert "<script>alert(1)</script>" in visible(report).replace("\n", "")
    assert "‮" not in visible(report) and "漢" not in visible(report)


def test_clean_keeps_only_what_the_font_can_draw():
    assert svg.clean(" a\tb\n漢\x07 ≥é ") == "a b ? ≥é"
    assert svg.escape("<&>") == "&lt;&amp;&gt;"
    assert "".join(svg.wrap("W" * 50, 60, 12)) == "W" * 50
    text, size = svg.fit("A very long name that will not fit", 60, 12)
    assert text.endswith("…") and svg.width(text, size) <= 60


# ------------------------------------------------------------------ content


@pytest.mark.parametrize("name", CASES)
def test_every_stored_caution_and_limitation_is_shown(name):
    result, info, _ = cases()[name]
    text = flat(draw(name))
    assert "RESEARCH USE ONLY" in text.split("RNA sample report")[0]
    for message in [*result.warnings, *result.limitations,
                    *(c.message for c in result.lineage.cautions),
                    *(c.message for c in result.expressed_program.cautions)]:
        assert message in text
    assert result.versions.bundle_id in text
    joined = text.replace(" ", "")
    assert info.sample_id in joined


CODES = re.compile(r"\b[a-z0-9]+(?:_[a-z0-9]+)+\b")


@pytest.mark.parametrize("name", CASES)
def test_no_internal_codes_in_the_text(name):
    assert not CODES.findall(visible(draw(name)))


def test_every_reason_has_words():
    """A new status or reason must not reach the page as its code, or crash it."""
    result = cases()["concordant"][0].model_copy(deep=True)
    fields = type(result.lineage).model_fields
    for status in fields["status"].annotation.__args__:
        for reason in fields["reason"].annotation.__args__:
            result.lineage.status, result.lineage.reason = status, reason
            for text in (words.lineage_value(result), words.lineage_detail(result),
                         words.lineage_sentence(result)):
                assert text and not CODES.findall(text)
    fields = type(result.expressed_program).model_fields
    for status in fields["status"].annotation.__args__:
        for reason in fields["reason"].annotation.__args__:
            result.expressed_program.status, result.expressed_program.reason = status, reason
            for text in (words.program_value(result), words.program_detail(result),
                         words.program_sentence(result)):
                assert text and not CODES.findall(text)


def test_discordant_names_the_resembled_cohort_and_the_lineage():
    result = cases()["discordant"][0]
    assert (result.discordance.state, result.lineage.call) == ("discordant", "Neuroendocrine")
    text = flat(draw("discordant"))
    assert "The sample resembles Lung adenocarcinoma (LUAD) more than its declared cancer type" in text
    assert "the lineage markers that stand out are those of the Neuroendocrine program" in text
    assert "LUAD (nearest)" in text and "LUAD, most of the neighbors" in text
    assert {"DLL3", "SEZ6"} <= set(result.sections.lineage)
    assert "LUAD (nearest)" not in flat(draw("concordant"))


def test_agreement_counts_related_cohorts_by_name():
    """A lung adenocarcinoma's agreeing votes may include squamous ones."""
    result = analyze(sample("LUAD"), "LUAD")
    assert result.declared_cancer.concordant_cohorts == ["LUAD", "LUSC"]
    assert words.agreeing(result) == "Lung adenocarcinoma (LUAD) or the related LUSC"


def test_headline_gene_is_the_best_score_not_the_first_standard_target():
    result = cases()["concordant"][0]
    first = next(c for c in result.candidates if c.rank == 1)
    top = words.top_candidate(result)
    assert top.s > first.s and first.low and top.symbol in ("DLL3", "SEZ6")
    assert top.rank != 1
    tile = panel_text(draw("concordant"), "Highest-scoring gene")
    assert tile.startswith(f"HIGHEST-SCORING GENE {top.symbol} ")
    assert f"Lineage target, no. {top.rank} in this report." in tile and first.symbol not in tile


def lineage_case():
    """A called program at +3.00 beside a weak runner-up (+0.34). AXL is a target
    of the runner-up, DLL3 of the call, CD276 of both."""
    result = cases()["discordant"][0].model_copy(deep=True)
    lineage = result.lineage
    weak = next(g for g in lineage.groups if g.name.startswith("Mesenchymal"))
    weak.score, lineage.runner_up, lineage.runner_up_credited = 0.34, weak.name, True
    genes = {c.symbol: c for c in result.candidates}
    for symbol in ("DLL3", "AXL", "CD276"):
        groups = {"DLL3": [lineage.call], "AXL": [weak.name], "CD276": [lineage.call, weak.name]}
        genes[symbol].lineage_groups = groups[symbol]
        genes[symbol].l = 0.5 if symbol == "AXL" else 1.0
    for candidate in result.candidates:
        if candidate.symbol not in ("DLL3", "AXL", "CD276"):
            candidate.lineage_groups, candidate.l = [], 0.0
    genes["AXL"].section, genes["AXL"].rank = "lineage", 8
    return result


def test_lineage_credit_names_its_program_and_role():
    result = lineage_case()
    report = render_svg(result, INFO, bundle())
    called = "Called lineage: Neuroendocrine (score +3.00)"
    weak = "Runner-up lineage: Mesenchymal / EMT / stromal (score +0.34)"
    expected = {"DLL3": [called], "AXL": [weak], "CD276": [called, weak]}
    table = panel_text(report, "Top targets")
    for symbol, links in expected.items():
        card = panel_text(report, symbol)
        for link in (called, weak):
            assert (link in card) is (link in links), (symbol, link)
    # The table's cells wrap, and its rows are read in column order.
    assert table.count(called) == 2 and table.count(weak) == 2
    assert "Called lineage" not in panel_text(report, "NECTIN4")
    text = flat(report)
    assert ("l: 1 for a gene of the called lineage, 0.5 for one of the runner-up only, "
            "otherwise 0. e:") in text
    assert "lineage that stands out. e:" not in text


def test_no_called_lineage_credits_no_gene():
    result = cases()["ambiguous"][0]
    assert result.lineage.call is None and result.lineage.runner_up
    assert not any(c.l or c.lineage_groups for c in result.candidates)
    text = flat(draw("ambiguous"))
    assert "Called lineage:" not in text and "Runner-up lineage:" not in text
    assert "otherwise 0; no lineage was called here, so it is 0 for all. e:" in text


@pytest.mark.parametrize("name", CASES)
def test_shown_lineage_credit_matches_the_stored_groups(name):
    """The role the report states is the one the analysis gave credit for."""
    result = cases()[name][0]
    for candidate in result.candidates:
        links = words.lineage_links(candidate, result)
        if candidate.section == "lineage" and name != "crowded":  # its sections are made up
            assert links
        credit = (1.0 if any(link.startswith("Called") for link in links) else
                  0.5 if any(link.startswith("Runner-up") for link in links) else 0.0)
        assert candidate.l == credit


def test_missing_genes_are_not_zero():
    text = flat(draw("missing_genes"))
    assert "Not measured in this upload" in text
    assert "Not measured, and not counted as zero: NECTIN4." in text
    assert "0.0 TPM" not in text


def test_near_threshold_is_flagged():
    result, info, reference = cases()["typical"]
    result = result.model_copy(deep=True)
    assert "Close to the cutoff" not in flat(render_svg(result, info, reference))
    result.lineage.groups[0].near_threshold = result.lineage.near_threshold = True
    text = flat(render_svg(result, info, reference))
    assert text.count("Close to the cutoff") == 2  # in the summary and at the group


def test_boxes_without_samples_say_so():
    text = visible(draw("concordant"))
    note = "Box from stored quantiles; no individual tumors for this gene"
    shown = [c.symbol for c in cases()["concordant"][0].candidates if c.section]
    without = [s for s in shown if bundle().samples(s, "BLCA") is None]
    assert without and without != shown
    assert text.count(note) == len(without)


def test_another_bundle_is_never_drawn():
    same, other = draw("discordant"), draw("mismatched_bundle")
    assert same.has_reference and not other.has_reference
    text = flat(other)
    for what in ("t-SNE map", "Expression distributions", "Marker distributions"):
        assert f"{what} not drawn: this result was made with other reference data" in text
    assert "All cohorts, by cancer type" not in text
    assert "8,234 TPM" in text  # the stored values stay
    result, info, _ = cases()["discordant"]
    missing = flat(render_svg(result, info, None))
    assert "the reference data is not loaded on this server" in missing


def test_markers_are_drawn_where_the_analysis_measured_them():
    """A marker's position comes from its stored z; for a displayed gene, whose
    value is stored too, both must agree."""
    result, info, reference = cases()["discordant"]
    context = build._Context(result, info, reference)
    stored = {c.symbol: c.expression.x for c in result.candidates}
    checked = 0
    for group in result.lineage.groups:
        for marker, _, x in build._marker_rows(context, group):
            if marker.symbol in stored:
                assert x == pytest.approx(stored[marker.symbol])
                checked += 1
    assert checked > 5


def test_pooled_box_uses_the_median_of_the_analysis():
    reference = bundle()
    for gene in ("NECTIN4", "ERBB2"):
        median, _ = reference.median_mad(gene, reference.cohorts)
        assert reference.quantiles(gene, reference.cohorts, [0.5]) == [pytest.approx(median)]


def test_no_genes_to_show():
    result, info, reference = cases()["typical"]
    result = result.model_copy(deep=True)
    for candidate in result.candidates:
        candidate.section = candidate.rank = None
    text = flat(render_svg(result, info, reference))
    assert text.count("No gene met the conditions for display.") == 3


# --------------------------------------------------------------- conversion


async def test_pdf_and_png(tmp_path):
    report = draw("discordant")
    pdf = await convert.convert(report.svg, "pdf", report.height)
    assert pdf.startswith(b"%PDF-") and b"%%EOF" in pdf[-32:]
    assert pdf == await convert.convert(report.svg, "pdf", report.height)
    png = await convert.convert(report.svg, "png", report.height)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    w, h = struct.unpack(">II", png[16:24])
    assert w == pytest.approx(1.5 * build.WIDTH, abs=2)
    assert h == pytest.approx(1.5 * report.height, abs=2)
    if shutil.which("pdftotext"):
        (tmp_path / "r.pdf").write_bytes(pdf)
        text = subprocess.run(["pdftotext", str(tmp_path / "r.pdf"), "-"], capture_output=True,
                              text=True, check=True).stdout
        assert "RESEARCH USE ONLY" in text and SAMPLE_ID in text and "NECTIN4" in text


def test_png_pixels_are_bounded():
    assert convert.png_scale(4000) == 1.5
    scale = convert.png_scale(200_000)
    assert convert.SVG_WIDTH * 200_000 * scale ** 2 <= convert.MAX_PNG_PIXELS * 1.001


async def test_conversion_limits(caplog):
    with pytest.raises(ConversionFailed, match="too long"):
        await convert.convert(draw("typical").svg, "png", 4000, timeout=0.001)
    with pytest.raises(ConversionFailed, match="too large"):
        await convert.convert(b" " * (convert.MAX_SVG_BYTES + 1), "png", 10)
    with pytest.raises(ConversionFailed) as caught:
        await convert.convert(f"<svg>{SAMPLE_ID}".encode(), "pdf", 10)
    assert SAMPLE_ID not in str(caught.value) and SAMPLE_ID not in caplog.text


async def test_limiter_refuses_a_long_line():
    limiter = Limiter(concurrency=1, waiting=0)
    async with limiter.slot():
        with pytest.raises(ReportBusy):
            async with limiter.slot():
                pass
    async with limiter.slot():
        pass


def test_info_is_the_only_source_of_the_sample_id():
    """The stored result carries none, so neither does anything made from it."""
    assert SAMPLE_ID not in cases()["concordant"][0].model_dump_json()
    assert INFO.sample_id == SAMPLE_ID
