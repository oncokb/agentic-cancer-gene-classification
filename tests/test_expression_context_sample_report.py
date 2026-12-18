"""The RNA sample report: what it says, how it is laid out, and its PDF/PNG."""

from __future__ import annotations

import asyncio
import http.server
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

from src.expression_context.sample_analysis.config import AnalysisConfig
from src.expression_context.sample_report import build, convert, svg, words
from src.expression_context.sample_report.build import render_svg
from src.expression_context.sample_report.convert import ConversionFailed, Limiter, ReportBusy
from tests.expression_context_analysis_helpers import FINE_PANEL, _arrays, sample
from tests.expression_context_report_helpers import (
    INFO,
    RUN_ID,
    SAMPLE_ID,
    analyze,
    bundle,
    cases,
    inputs,
)

pytestmark = pytest.mark.no_real_redis
ROOT = Path(__file__).resolve().parents[1]
NS = "{http://www.w3.org/2000/svg}"
CASES = ("concordant", "discordant", "typical", "ambiguous", "insufficient_coverage",
         "missing_genes", "no_cohort", "uncovered_cancer", "mismatched_bundle", "crowded",
         "longest_fields")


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


def test_longest_fields_are_the_upload_limits():
    from src.expression_context.sample_runs.models import SAMPLE_ID_PATTERN
    from src.expression_context.sample_runs.service import MAX_ASSAY_CHARS

    info = cases()["longest_fields"][1]
    assert SAMPLE_ID_PATTERN.match(info.sample_id) and not SAMPLE_ID_PATTERN.match(info.sample_id + "W")
    assert len(info.assay) == MAX_ASSAY_CHARS
    report = draw("longest_fields")
    assert len(report.svg) < 2_000_000
    text = visible(report).replace("\n", "")
    assert info.sample_id in text.replace(" ", "") and "<&>" in text


# ----------------------------------------------- the converter's child process


def _gone(pid: int) -> bool:
    """Ended and reaped: a zombie still answers signal 0."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.fixture
def children(monkeypatch):
    made = []
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        process = await real(*args, **kwargs)
        made.append((process, args, kwargs))
        return process

    monkeypatch.setattr(convert.asyncio, "create_subprocess_exec", spy)
    return made


async def _until(condition, seconds=60.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


async def test_timeout_kills_and_reaps_the_child(children):
    report = draw("crowded")
    with pytest.raises(ConversionFailed, match="too long"):
        await convert.convert(report.svg, "png", report.height, timeout=0.3)
    (process, args, kwargs), = children
    assert process.returncode is not None and _gone(process.pid)
    # Nothing but a pipe carries the SVG, and the child gets no environment.
    assert kwargs["env"] == {} and kwargs["stdin"] == asyncio.subprocess.PIPE
    assert all(isinstance(a, str) and not a.endswith(".svg") for a in args)


async def test_cancelled_request_kills_the_child_and_frees_its_slot(children):
    report = draw("crowded")
    limiter = Limiter(concurrency=1, waiting=0)

    async def request():
        async with limiter.slot():
            await convert.convert(report.svg, "png", report.height)

    task = asyncio.create_task(request())
    await _until(lambda: children)
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    process = children[0][0]
    assert process.returncode is not None and _gone(process.pid)
    async with limiter.slot():  # would be ReportBusy if the slot were still held
        pass


SERVER = """
import sys
import uvicorn
from fastapi import FastAPI
from src.expression_context.sample_report import convert

svg, height = open(sys.argv[2], "rb").read(), float(sys.argv[3])
app = FastAPI()

@app.get("/png")
async def png():
    return len(await convert.convert(svg, "png", height))

uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
"""


@pytest.mark.parametrize("signals", [(signal.SIGTERM,), (signal.SIGTERM, signal.SIGINT)],
                         ids=["graceful", "forced"])
def test_app_shutdown_leaves_no_child_and_does_not_hang(tmp_path, signals):
    """SIGTERM lets the conversion finish (it has its own timeout); an interrupt
    after it forces the exit, which cancels it. Either way the child goes with the app."""
    if not shutil.which("pgrep"):
        pytest.skip("needs pgrep")
    report = draw("crowded")
    (tmp_path / "server.py").write_text(SERVER)
    (tmp_path / "r.svg").write_bytes(report.svg)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = subprocess.Popen(
        [sys.executable, str(tmp_path / "server.py"), str(port), str(tmp_path / "r.svg"),
         str(report.height)], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)})
    answer = {}
    try:
        deadline = time.monotonic() + 120
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                assert server.poll() is None and time.monotonic() < deadline
                time.sleep(0.1)

        def get():
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/png", timeout=180) as r:
                    answer["status"] = r.status
            except Exception as exc:  # the forced exit drops the connection
                answer["error"] = type(exc).__name__

        client = threading.Thread(target=get)
        client.start()
        worker = None
        while worker is None:
            found = subprocess.run(["pgrep", "-P", str(server.pid)], capture_output=True, text=True)
            worker = int(found.stdout.split()[0]) if found.stdout.split() else None
            assert time.monotonic() < deadline
            time.sleep(0.02)
        started = time.monotonic()
        for sent in signals:
            server.send_signal(sent)
            time.sleep(0.3)
        server.wait(timeout=convert.TIMEOUT_SECONDS + 30)  # no hang
        took = time.monotonic() - started
        client.join(timeout=30)
        ended = time.monotonic() + 5  # the child notices within a fraction of a second
        while not _gone(worker) and time.monotonic() < ended:
            time.sleep(0.05)
        assert _gone(worker), "the conversion outlived the app"
        if len(signals) == 1:
            assert answer.get("status") == 200
        else:
            assert took < 20 and "status" not in answer
    finally:
        if server.poll() is None:
            server.kill()
            server.wait()


def test_the_converter_writes_no_file(tmp_path):
    """Run as ``convert`` runs it, but with every place a program could write to
    pointed at empty folders: they stay empty."""
    report = draw("discordant")
    places = {name: tmp_path / name for name in ("cwd", "tmp", "home", "cache")}
    for path in places.values():
        path.mkdir()
    env = {"TMPDIR": str(places["tmp"]), "TEMP": str(places["tmp"]), "HOME": str(places["home"]),
           "XDG_CACHE_HOME": str(places["cache"])}
    for kind in ("pdf", "png"):
        out = subprocess.run([sys.executable, "-I", str(convert.WORKER), kind, "72",
                              str(os.getpid())],
                             input=report.svg, capture_output=True, cwd=places["cwd"], env=env,
                             timeout=120, check=True).stdout
        assert out[:4] in (b"%PDF", b"\x89PNG")
    assert [p for path in places.values() for p in path.rglob("*")] == []


# ------------------------------------------------------------- Typst isolation


def _png(rgb) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\x00" + bytes(rgb) * 40 for _ in range(40))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 40, 40, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


async def test_typst_loads_no_file_and_no_url(tmp_path):
    """An SVG that points at a local file or a URL: neither is embedded or fetched."""
    image = tmp_path / "red.png"
    image.write_bytes(_png((255, 0, 0)))
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            body = _png((0, 0, 255))
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/blue.png"
    links = [str(image), image.as_uri(), url, "red.png", "../red.png"]

    def document(extra: str) -> bytes:
        return (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
                f'width="{convert.SVG_WIDTH}" height="100" viewBox="0 0 {convert.SVG_WIDTH} 100">'
                f'<rect width="100%" height="100%" fill="#fff"/>{extra}</svg>').encode()

    outcomes = set()
    try:
        for kind in ("pdf", "png"):
            plain = await convert.convert(document(""), kind, 100)
            for link in links:  # one at a time: one refusal must not hide another
                for attribute in ("href", "xlink:href"):
                    linked = document(f'<image x="20" y="20" width="40" height="40" '
                                      f'{attribute}="{link}"/>')
                    try:
                        output = await convert.convert(linked, kind, 100)
                    except ConversionFailed:
                        outcomes.add("refused")  # nothing embedded either
                        continue
                    outcomes.add("ignored")
                    assert b"/Image" not in output if kind == "pdf" else output == plain
    finally:
        server.shutdown()
    assert hits == [] and outcomes


# --------------------------------------------------- numbers, checked outside


def _independent_x(values) -> dict:
    """The sample's log2(TPM+1) over the fixture's genes, as the bundle defines it:
    below 1e-4 is zero, the present genes are rescaled to a million."""
    genes = list(_arrays()["genome_stats.npz"]["genes"])
    tpm = np.zeros(len(genes))
    for symbol, value in values.items():
        tpm[genes.index(symbol)] += value
    tpm[tpm < 1e-4] = 0
    x = np.log2(tpm * 1e6 / tpm.sum() + 1)
    return {g: float(x[i]) for i, g in enumerate(genes) if g in values}


def _midrank(x: float, grid, levels) -> float:
    grid, x = np.asarray(grid, np.float32), np.float32(x)
    ties = np.flatnonzero(grid == x)
    if len(ties):
        return float(levels[ties[0]] + levels[ties[-1]]) / 2
    return float(np.interp(x, grid, levels, left=0.0, right=1.0))


class Fixture:
    def __init__(self):
        arrays = _arrays()
        self.stats, self.panel = arrays["genome_stats.npz"], arrays["panel.npz"]
        self.genes = list(self.stats["genes"])
        self.cohorts = list(self.stats["cohorts"])

    def grid(self, gene, cohort):
        c = self.cohorts.index(cohort)
        if gene in FINE_PANEL:
            row = list(self.panel["genes"]).index(gene)
            return self.panel["quantiles"][row, c], self.panel["quantile_levels"]
        return self.stats["quantiles"][self.genes.index(gene), c], self.stats["quantile_levels"]

    def percentile(self, gene, x, cohorts):
        sizes = [int(self.stats["n"][self.cohorts.index(c)]) for c in cohorts]
        ranks = [_midrank(x, *self.grid(gene, c)) for c in cohorts]
        return 100 * sum(n * r for n, r in zip(sizes, ranks)) / sum(sizes)

    def z(self, gene, x, cohort, config=AnalysisConfig()):
        row, c = self.genes.index(gene), self.cohorts.index(cohort)
        median, mad = float(self.stats["median"][row, c]), float(self.stats["mad"][row, c])
        scale = config.mad_scale * mad
        return (x - median) / max(scale, config.z_scale_floor), scale < config.z_scale_floor


def _number(text: str) -> float:
    return float(text.replace(",", "").replace("−", "-").replace("+", ""))


def _shown(text: str, expected: float, decimals: int) -> None:
    """``text`` is ``expected`` rounded to ``decimals``."""
    assert abs(_number(text) - expected) <= 0.5 * 10 ** -decimals + 1e-6, (text, expected)


def _tpm_shown(text: str, x: float) -> None:
    tpm = 2 ** x - 1
    if text == "<0.1":
        assert 0 < tpm < 0.05
    else:
        _shown(text, tpm, 0 if tpm >= 99.95 else 1)


def _percentile_shown(text: str, expected: float) -> None:
    if text == ">99.9":
        assert 99.95 <= expected < 100
    elif text == "<0.1":
        assert 0 < expected < 0.05
    else:
        _shown(text, expected, 1)


def _parts(group):
    texts = [(float(t.get("x")), float(t.get("y")), t.text, t.get("text-anchor"))
             for t in group.iter(f"{NS}text")]
    diamonds = [tuple(map(float, re.match(r"M(-?[\d.]+) (-?[\d.]+)l", p.get("d")).groups()))
                for p in group.iter(f"{NS}path") if p.get("fill") == build.SAMPLE]
    ticks = sorted((x, int(t.replace(",", ""))) for x, y, t, anchor in texts
                   if anchor == "middle" and re.fullmatch(r"\d[\d,]*", t or ""))
    return texts, diamonds, ticks


def _px(ticks, x: float) -> float:
    """Where the axis puts log2(TPM+1) = x, from its first and last tick label."""
    (a, low), (b, high) = ticks[0], ticks[-1]
    low, high = np.log2(low + 1), np.log2(high + 1)
    return a + (b - a) * (x - low) / (high - low)


def test_printed_and_drawn_numbers_match_the_fixture():
    """TPM, z, percentiles and the sample's position, for every displayed gene and
    lineage marker of two cases, against values computed here from the fixture."""
    seen = {"genes": [], "markers": [], "zero_heavy": 0, "floored": 0, "missing": 0, "non_panel": 0}
    for name in ("concordant", "missing_genes"):
        _check_numbers(name, seen)
    assert len(set(seen["genes"])) >= 8 and len(set(seen["markers"])) >= 8, seen
    assert seen["zero_heavy"] and seen["floored"] and seen["non_panel"], seen
    assert seen["missing"] >= 2, seen


def _check_numbers(name, seen):
    values, declared = inputs()[name]
    result = cases()[name][0]
    assert result.lineage.z_reference == "declared" and result.declared_cancer.cohorts == [declared]
    x_of, fixture = _independent_x(values), Fixture()
    root = tree(draw(name))
    groups = {g.find(f"{NS}title").text: g for g in root if g.get("data-box")}

    for candidate in (c for c in result.candidates if c.section):
        texts, diamonds, ticks = _parts(groups[candidate.symbol])
        gene = candidate.symbol
        if gene not in values:
            seen["missing"] += 1
            assert diamonds == [] and any(t == "Not measured in this upload" for *_, t, _ in texts)
            assert [t for *_, t, _ in texts if t.startswith("Percentile")] == []
            seen["genes"].append(gene)
            continue
        x = x_of[gene]
        tpm, = [t[:-4] for *_, t, _ in texts if t and re.fullmatch(r"[\d,.<]+ TPM", t)]
        _tpm_shown(tpm, x)
        rows = {y: t[len("Percentile "):] for _, y, t, _ in texts if t.startswith("Percentile ")}
        zs = {y - 13: t[2:] for _, y, t, _ in texts if t.startswith("z ")}
        labels = {y: t for gx, y, t, anchor in texts if y in rows and anchor is None}
        for y, shown in rows.items():
            cohorts = [declared] if labels[y] == declared else fixture.cohorts
            assert labels[y] in (declared, "All cohorts"), labels[y]
            _percentile_shown(shown, fixture.percentile(gene, x, cohorts))
            if labels[y] == declared:
                z, floored = fixture.z(gene, x, declared)
                _shown(zs[y], z, 1)
                seen["floored"] += floored
        assert len(diamonds) == len(rows) and len(ticks) >= 2
        for dx, _ in diamonds:
            assert abs(dx - _px(ticks, x)) <= 0.3, (gene, dx, _px(ticks, x))
        median = float(fixture.stats["median"][fixture.genes.index(gene),
                                                fixture.cohorts.index(declared)])
        seen["zero_heavy"] += median == 0
        seen["non_panel"] += gene not in FINE_PANEL
        seen["genes"].append(gene)

    for group in result.lineage.groups:
        texts, diamonds, ticks = _parts(groups[group.name])
        symbols = {y - 4: t for gx, y, t, _ in texts if t in {m.symbol for m in group.markers}}
        for marker in group.markers:
            y, = [y for y, t in symbols.items() if t == marker.symbol]
            row = [t for _, ty, t, _ in texts if ty == y + 4 and t != marker.symbol]
            here = [dx for dx, dy in diamonds if abs(dy + 5.5 - y) < 0.2]
            if marker.symbol not in values:
                assert "not measured" in row and here == []
                seen["missing"] += 1
                seen["markers"].append(marker.symbol)
                continue
            x = x_of[marker.symbol]
            z, floored = fixture.z(marker.symbol, x, declared)
            shown_z, = [t for t in row if re.fullmatch(r"[+−]?\d+\.\d", t)]
            _shown(shown_z, z, 1)
            dx, = here
            assert abs(dx - _px(ticks, x)) <= 0.3, (marker.symbol, dx, _px(ticks, x))
            seen["floored"] += floored
            seen["zero_heavy"] += float(fixture.stats["median"][
                fixture.genes.index(marker.symbol), fixture.cohorts.index(declared)]) == 0
            seen["non_panel"] += marker.symbol not in FINE_PANEL
            seen["markers"].append(marker.symbol)


@pytest.mark.parametrize("name", CASES)
def test_gene_symbols_are_never_shortened(name):
    """Each displayed gene appears whole on one line in its panel and its table row,
    and each lineage marker in its row."""
    result = cases()[name][0]
    texts = [t.text for t in tree(draw(name)).iter(f"{NS}text")]
    symbols = {c.symbol for c in result.candidates if c.section}
    symbols |= {m.symbol for g in result.lineage.groups for m in g.markers}
    for symbol in symbols:
        assert symbol in texts, symbol
    for candidate in (c for c in result.candidates if c.section):
        assert texts.count(candidate.symbol) >= 2, candidate.symbol
    assert not [t for t in texts if t.endswith("…") and t.rstrip("…") and
                any(s.startswith(t.rstrip("…")) for s in symbols)]


def test_long_symbols_stay_readable():
    root = tree(draw("crowded"))
    sizes = {}
    for t in root.iter(f"{NS}text"):
        sizes.setdefault(t.text, []).append(float(t.get("font-size")))
    assert min(sizes["AVERYLONGGENESYMBOLTHATNOBODYUSES1"]) >= 9  # panel and table
    assert sizes["AVERYLONGGENESYMBOLTHATNOBODYUSES1"][0] >= 12
    assert min(sizes["ANOTHERLONGGENESYMBOL99"]) >= 9
    assert all(min(v) >= 11 for k, v in sizes.items() if k in {"TACSTD2", "ERBB2", "CEACAM5"})
    longest = "W" * 64  # the longest symbol the upload parser accepts
    assert svg.width(longest, svg.shrink(longest, 100, 12)) <= 100


HELD = """
import os, subprocess, sys
fifo, worker, stdin = sys.argv[1], sys.argv[2], int(sys.argv[3])
# The worker's process waits at the gate, then becomes the worker. This process
# is its parent and the "app": it gives its own pid, as convert() does, and ends.
gate = ("import os, sys; open(sys.argv[1], 'rb').read(1); "
        "os.execv(sys.executable, [sys.executable, '-I', *sys.argv[2:]])")
child = subprocess.Popen([sys.executable, "-c", gate, fifo, worker, "png", "72", str(os.getpid())],
                         stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         pass_fds=(stdin,))
print(child.pid, flush=True)
"""


def test_a_worker_that_starts_after_its_app_ended_exits(tmp_path):
    """The app can end between spawning the worker and the worker's first line;
    the worker, by then another process's child, must still notice."""
    fifo = tmp_path / "gate"
    os.mkfifo(fifo)
    read, write = os.pipe()  # the worker's stdin, kept open: it would wait forever
    read_open = True
    worker = None
    try:
        app = subprocess.run([sys.executable, "-c", HELD, str(fifo), str(convert.WORKER), str(read)],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                             pass_fds=(read,), timeout=60, check=True)
        worker = int(app.stdout)
        os.close(read)
        read_open = False  # its number may be reused, by the gate for one
        assert not _gone(worker)  # held at the gate, its app gone
        deadline = time.monotonic() + 60
        while True:  # open the gate once the worker waits at it: no fixed sleep
            try:
                gate = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError:  # no reader yet
                assert not _gone(worker) and time.monotonic() < deadline
                time.sleep(0.02)
        os.write(gate, b"x")
        os.close(gate)
        deadline = time.monotonic() + 30
        while not _gone(worker) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _gone(worker), "the worker outlived its app"
    finally:
        if worker is not None and not _gone(worker):
            os.kill(worker, signal.SIGKILL)
        if read_open:
            os.close(read)
        os.close(write)


def test_interactive_cells_match_export():
    import json

    report = draw("concordant")
    table = tree(report).find(f".//{NS}g[@data-kind='targets']")
    _, *rows = json.loads(table.get("data-values"))
    printed = panel_text(report, "Top targets")
    assert rows
    for row in rows:
        assert row[1].split(" · ")[0] in printed
        assert all(value in printed for value in row[5:10])
        assert row[-1].split(" · ")[0] in printed
