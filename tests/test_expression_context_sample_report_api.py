"""Report page and downloads: access, states, headers, and nothing leaking."""

from __future__ import annotations

import logging
import re
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.config import settings as acgc_settings
from src.expression_context import register_expression_context
from src.expression_context import web
from src.expression_context.sample_analysis.reference import ReferenceProvider
from src.expression_context.sample_report import router as report_router
from src.expression_context.sample_report.convert import ConversionFailed, ReportBusy
from tests.expression_context_analysis_helpers import write_bundle
from tests.expression_context_helpers import (
    FakeLiteratureGate,
    make_service,
    make_settings,
    seeded_bundles,
)
from tests.test_expression_context_sample_analysis_api import (
    SAMPLE_ID,
    Gate,
    Harness,
    _attach_dna,
    upload,
    wait_for,
)
from src import auth
from tests.test_expression_context_samples_api import ADMIN, CURATOR, OTHER, SAME_ORIGIN, URL, VIEWER

pytestmark = [
    pytest.mark.no_real_redis,
    pytest.mark.httpx_mock(assert_all_responses_were_requested=False),
]
ROOT = Path(__file__).resolve().parents[1]
KINDS = {"svg": ("image/svg+xml", b"<svg "), "pdf": ("application/pdf", b"%PDF-"),
         "png": ("image/png", b"\x89PNG")}


def page_url(run_id):
    return f"/expression-context/samples/{run_id}/report"


def every_url(run_id):
    return [page_url(run_id), *(f"{URL}/{run_id}/report.{kind}" for kind in KINDS)]


@pytest.fixture(scope="module")
def bundle_dir(tmp_path_factory):
    path = tmp_path_factory.mktemp("bundle") / "v1"
    write_bundle(path)
    return path


class ReportHarness(Harness):
    def __init__(self, tmp_path, monkeypatch, reference_dir, **kwargs):
        super().__init__(tmp_path, monkeypatch, reference_dir, **kwargs)

        async def request_user(request):
            return self.user

        monkeypatch.setattr(web, "get_request_user", request_user)

        async def require_auth(request):
            if self.user is None:  # as the real one answers a signed-out request
                raise HTTPException(401, "Authentication required.",
                                    headers={"WWW-Authenticate": "Bearer"})
            return self.user

        monkeypatch.setattr(auth, "require_auth", require_auth)


@pytest.fixture
def harness(tmp_path, monkeypatch, bundle_dir):
    return ReportHarness(tmp_path, monkeypatch, bundle_dir)


def test_page_and_downloads(harness, caplog):
    caplog.set_level(logging.DEBUG)
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        page = client.get(page_url(run_id))
        assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
        assert page.headers["cache-control"] == "no-store"
        assert "RESEARCH USE ONLY" in page.text and SAMPLE_ID in page.text
        assert 'id="sr-rerun"' in page.text
        # The id is in the document only: not in its title, links or attributes.
        assert SAMPLE_ID not in re.search("<title>.*?</title>", page.text).group()
        assert not re.search(rf'="[^"]*{SAMPLE_ID}', page.text)
        for kind, (media, start) in KINDS.items():
            response = client.get(f"{URL}/{run_id}/report.{kind}")
            assert response.status_code == 200, response.text
            assert response.headers["content-type"] == media
            assert response.content.startswith(start)
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["content-disposition"] == (
                f'attachment; filename="rna-report-{run_id}.{kind}"')
            assert SAMPLE_ID not in str(response.headers)
            assert f'href="{URL}/{run_id}/report.{kind}"' in page.text
            if kind == "svg":
                assert response.text.strip() in page.text  # the same document
    assert SAMPLE_ID not in caplog.text


def test_content_security_policy_fits_the_page(harness):
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        page = client.get(page_url(run_id))
        policy = page.headers["content-security-policy"]
        assert "default-src 'none'" in policy and "unsafe" not in policy
        assert re.findall(r"<script([^>]*)>", page.text) == [
            ' src="/expression-context/samples/static/sample-report.js"']
        assert " style=" not in page.text and " onclick" not in page.text
        assert page.text.count("<style>") == 1
        for asset in re.findall(r'(?:src|href)="(/expression-context/samples/static/[^"]+)"', page.text):
            assert client.get(asset).status_code == 200
        assert client.get("/expression-context/samples/static/router.py").status_code == 404


def test_access(harness, monkeypatch):
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        for bad in ("not-a-run", "0" * 32):
            assert [client.get(u).status_code for u in every_url(bad)] == [404] * 4
        harness.user = OTHER
        assert [client.get(u).status_code for u in every_url(run_id)] == [404] * 4
        harness.user = VIEWER
        assert [client.get(u).status_code for u in every_url(run_id)] == [403] * 4
        harness.user = CURATOR.model_copy(update={"status": "disabled"})
        assert [client.get(u).status_code for u in every_url(run_id)] == [403] * 4
        harness.user = ADMIN
        assert [client.get(u).status_code for u in every_url(run_id)] == [200] * 4
        harness.user = None  # signed out
        response = client.get(page_url(run_id), follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == (
            f"/login?redirect_to=%2Fexpression-context%2Fsamples%2F{run_id}%2Freport")
        harness.user = ADMIN
        monkeypatch.setattr(acgc_settings, "auth_enabled", False)
        assert [client.get(u).status_code for u in every_url(run_id)] == [403] * 4
        monkeypatch.setattr(acgc_settings, "auth_enabled", True)
        harness.user = CURATOR
        assert client.delete(f"{URL}/{run_id}", headers=SAME_ORIGIN).status_code == 204
        assert [client.get(u).status_code for u in every_url(run_id)] == [404] * 4


def test_deleted_while_drawing_is_404(harness, monkeypatch):
    draw = report_router.render_svg
    with TestClient(harness.app) as client:
        for index in range(2):
            run_id = upload(client)
            wait_for(client, run_id, "done")

            def draw_and_delete(*args, run_id=run_id):
                harness.store.runs.pop(run_id)
                return draw(*args)

            monkeypatch.setattr(report_router, "render_svg", draw_and_delete)
            assert client.get(every_url(run_id)[index]).status_code == 404


def test_without_the_samples_flag_there_are_no_routes():
    async def factory(app, settings):
        return make_service(gate=FakeLiteratureGate(), bundles=seeded_bundles())

    app = FastAPI()
    assert register_expression_context(app, settings=make_settings(), service_factory=factory)
    with TestClient(app) as client:
        assert [client.get(u).status_code for u in every_url("0" * 32)] == [404] * 4
        assert client.get("/expression-context/samples/static/sample-report.js").status_code == 404


def test_waiting_and_running(tmp_path, monkeypatch, bundle_dir):
    gate = Gate()
    harness = ReportHarness(tmp_path, monkeypatch, bundle_dir, analyze=gate)
    with TestClient(harness.app) as client:
        try:
            running = upload(client)
            wait_for(client, running, "analyzing")
            waiting = upload(client)
            for run_id, state, words in ((running, "analyzing", "The analysis is running."),
                                         (waiting, "queued", "The analysis is waiting to start.")):
                page = client.get(page_url(run_id))
                assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
                assert words in page.text and f'data-state="{state}"' in page.text
                assert "Research use only" in page.text
                assert 'id="sr-rerun"' not in page.text and "<svg" not in page.text
                for kind in KINDS:
                    response = client.get(f"{URL}/{run_id}/report.{kind}")
                    assert response.status_code == 409
                    assert response.json()["detail"]["code"] == state
                    assert response.headers["cache-control"] == "no-store"
        finally:
            gate.release.set()
        wait_for(client, waiting, "done")


def test_failed_run_offers_a_rerun(tmp_path, monkeypatch, bundle_dir):
    def explode(*args, **kwargs):
        raise RuntimeError(SAMPLE_ID)

    harness = ReportHarness(tmp_path, monkeypatch, bundle_dir, analyze=explode)
    with TestClient(harness.app) as client:
        run_id = upload(client)
        reason = wait_for(client, run_id, "failed").json()["reason"]
        page = client.get(page_url(run_id))
        assert "The analysis failed" in page.text and reason["message"].split(".")[0] in page.text
        assert 'id="sr-rerun"' in page.text and 'data-state="stopped"' in page.text
        assert SAMPLE_ID not in page.text
        assert client.get(f"{URL}/{run_id}/report.pdf").status_code == 409


def test_reference_unavailable_offers_none(tmp_path, monkeypatch):
    harness = ReportHarness(tmp_path, monkeypatch, None)
    with TestClient(harness.app) as client:
        page = client.get(page_url(upload(client)))
        assert "no reference bundle is configured" in page.text
        assert 'id="sr-rerun"' not in page.text


@pytest.mark.parametrize("loaded", [True, False])
def test_result_of_another_bundle(harness, loaded):
    """The stored result is still shown, without anything from the loaded bundle."""
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        reference = harness.app.state.expression_context_samples.analysis.reference
        if loaded:
            reference._reference.bundle_id = "e" * 64
        else:
            reference._reference, reference.unavailable_reason = None, "Unavailable."
        page = client.get(page_url(run_id))
        assert page.status_code == 200 and "left out" in page.text
        assert "All cohorts, by cancer type" not in page.text
        assert ('id="sr-rerun"' in page.text) is loaded


@pytest.mark.parametrize("change", [{"schema_version": "2"}, {"lineage": None}])
def test_result_of_another_format(harness, change, caplog):
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        runner = harness.app.state.expression_context_samples.analysis
        load = runner._load
        runner._load = lambda *args: {"result": {**load(*args)["result"], **change}}
        page = client.get(page_url(run_id))
        assert "This result needs a new analysis" in page.text and 'id="sr-rerun"' in page.text
        assert client.get(f"{URL}/{run_id}/report.svg").json()["detail"]["code"] == "unsupported_result"
    assert "NECTIN4" not in caplog.text


def test_failed_conversion_is_503(harness, monkeypatch, caplog):
    async def fail(*args):
        raise ConversionFailed("The report could not be converted.")

    monkeypatch.setattr(report_router, "convert", fail)
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        response = client.get(f"{URL}/{run_id}/report.pdf")
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "conversion_failed"
        assert run_id in caplog.text and SAMPLE_ID not in caplog.text
        assert client.get(f"{URL}/{run_id}/report.svg").status_code == 200


def test_too_many_at_once_is_503_and_other_requests_go_on(harness, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    draw = report_router.render_svg

    def slow(*args):
        entered.set()
        assert release.wait(60)
        return draw(*args)

    monkeypatch.setattr(report_router, "render_svg", slow)
    monkeypatch.setattr(report_router, "Limiter",
                        lambda make=report_router.Limiter: make(concurrency=1, waiting=0))
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        first = SimpleNamespace(response=None)
        thread = threading.Thread(
            target=lambda: setattr(first, "response", client.get(page_url(run_id))))
        thread.start()
        try:
            assert entered.wait(60)
            busy = client.get(page_url(run_id))  # answered while the other is drawn
            assert busy.status_code == 503 and "Too many reports" in busy.text
            refused = client.get(f"{URL}/{run_id}/report.svg")
            assert refused.status_code == 503 and refused.headers["retry-after"]
        finally:
            release.set()
            thread.join()
        assert first.response.status_code == 200


def test_no_identifiers_from_the_example_files():
    """The layout examples hold patient data; only the placeholder may appear."""
    sources = [*(ROOT / "src/expression_context/sample_report").rglob("*.py"),
               ROOT / "docs/sample-report.md", *(ROOT / "tests").glob("*sample_report*.py"),
               ROOT / "tests/expression_context_report_helpers.py"]
    for path in sources:
        assert set(re.findall(r"P-\d{7}-T\d\d", path.read_text())) <= {"P-0000000-T01"}, path


class AlwaysBusy:
    @asynccontextmanager
    async def slot(self):
        raise ReportBusy
        yield


def test_every_refusal_is_no_store(tmp_path, monkeypatch, bundle_dir):
    """Errors are raised in the shared sample helpers, before any route sets a
    header: they must be no-store there, for the older routes too."""
    gate = Gate()
    harness = ReportHarness(tmp_path, monkeypatch, bundle_dir, analyze=gate)
    answers = []

    def check(case, urls, *statuses):
        for url, expected in zip(urls, statuses, strict=True):
            response = client.get(url, follow_redirects=False)
            answers.append((case, url, response.status_code))
            assert response.status_code == expected, (case, url, response.text)
            assert response.headers.get("cache-control") == "no-store", (case, url)

    with TestClient(harness.app) as client:
        try:
            queued = upload(client)
            gate.entered.wait(60)
            waiting = upload(client)  # behind the first: queued
            check("bad run id", every_url("not-a-run"), 404, 404, 404, 404)
            check("missing run", every_url("0" * 32), 404, 404, 404, 404)
            # The page tells a waiting run apart (200); downloads have no result yet.
            check("no result yet", every_url(waiting), 200, 409, 409, 409)
            setattr(harness.app.state, report_router.LIMITER_ATTR, AlwaysBusy())
            check("busy", every_url(waiting), 503, 503, 503, 503)
            delattr(harness.app.state, report_router.LIMITER_ATTR)
            harness.user = None
            check("signed out", every_url(waiting), 303, 401, 401, 401)
            harness.user = VIEWER
            check("viewer", every_url(waiting), 403, 403, 403, 403)
            harness.user = OTHER
            check("other curator", every_url(waiting), 404, 404, 404, 404)
            harness.user = CURATOR
            monkeypatch.setattr(acgc_settings, "auth_enabled", False)
            check("auth disabled", every_url(waiting), 403, 403, 403, 403)
            monkeypatch.setattr(acgc_settings, "auth_enabled", True)
            # The older routes, through the same helpers.
            older = [f"{URL}/{queued}", f"{URL}/{queued}/analysis"]
            harness.user = VIEWER
            check("viewer, older routes", older, 403, 403)
            harness.user = OTHER
            check("other curator, older routes", older, 404, 404)
            harness.user = None
            check("signed out, older routes", older, 401, 401)
            harness.user = CURATOR
            assert client.get(f"{URL}/{queued}").headers["cache-control"] == "no-store"
        finally:
            gate.release.set()
        wait_for(client, waiting, "done")
    # Status codes and bodies are those of the helpers, unchanged.
    assert len(answers) == 38


def test_tampered_bundle(tmp_path, monkeypatch, bundle_dir, caplog):
    """A result made with a good bundle, read after the bundle on disk was changed:
    the bundle is refused, and the stored result is still shown, without it."""
    copy = tmp_path / "bundle"
    shutil.copytree(bundle_dir, copy)
    harness = ReportHarness(tmp_path, monkeypatch, copy)
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        data = bytearray((copy / "panel.npz").read_bytes())
        data[len(data) // 2] ^= 0xFF
        (copy / "panel.npz").write_bytes(bytes(data))
        runner = harness.app.state.expression_context_samples.analysis
        runner.reference = ReferenceProvider(str(copy))  # as after a restart
        page = client.get(page_url(run_id))
        assert page.status_code == 200 and "left out" in page.text
        assert "the reference data is not loaded on this server" in page.text
        assert runner.reference.unavailable_reason is not None
        assert "All cohorts, by cancer type" not in page.text
        assert 'id="sr-rerun"' not in page.text  # a re-run would be refused
        for kind, (media, start) in KINDS.items():
            response = client.get(f"{URL}/{run_id}/report.{kind}")
            assert response.status_code == 200, response.text
            assert response.headers["content-type"] == media and response.content.startswith(start)
        svg = client.get(f"{URL}/{run_id}/report.svg").text
        assert "Reference data unavailable" in svg and "NECTIN4" in svg
    assert "rejected" in caplog.text and SAMPLE_ID not in caplog.text


def test_dna_leaves_the_report_unchanged(harness):
    """DNA is not in the report: attaching, replacing or removing it changes no byte."""
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")

        def documents():
            answers = [client.get(url) for url in every_url(run_id)]
            assert [a.status_code for a in answers] == [200] * 4
            return [a.content for a in answers]

        before = documents()
        for dna in ("SYN-DNA-1", "SYN-DNA-2"):
            _attach_dna(client, f"{URL}/{run_id}", dna)
            assert documents() == before
        assert client.delete(f"{URL}/{run_id}/impact", headers=SAME_ORIGIN).status_code == 204
        assert documents() == before


def test_deleting_a_run_removes_analysis_dna_and_report(harness):
    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        _attach_dna(client, f"{URL}/{run_id}")
        urls = [f"{URL}/{run_id}", f"{URL}/{run_id}/analysis", f"{URL}/{run_id}/impact",
                *every_url(run_id)]
        assert [client.get(url).status_code for url in urls] == [200] * 7
        assert client.delete(f"{URL}/{run_id}", headers=SAME_ORIGIN).status_code == 204
        for url in urls:
            response = client.get(url)
            assert response.status_code == 404, url
            assert response.headers["cache-control"] == "no-store", url
        assert not (harness.dir / run_id).exists() and run_id not in harness.store.runs


def test_refusals_across_dna_sample_and_report_routes_are_no_store(harness, monkeypatch):
    def check(expected, method, url, **kwargs):
        response = client.request(method, url, follow_redirects=False, **kwargs)
        assert response.status_code == expected, (method, url, response.text)
        assert response.headers.get("cache-control") == "no-store", (method, url)
        return response

    with TestClient(harness.app) as client:
        run_id = upload(client)
        wait_for(client, run_id, "done")
        run = f"{URL}/{run_id}"
        reads = [run, f"{run}/analysis", f"{run}/impact", f"{run}/normalized.tsv.gz",
                 f"{run}/report.svg"]
        writes = [("DELETE", run), ("POST", f"{run}/analysis"), ("PUT", f"{run}/impact"),
                  ("DELETE", f"{run}/impact")]
        check(404, "GET", f"{run}/impact")  # nothing attached
        check(404, "DELETE", f"{run}/impact", headers=SAME_ORIGIN)
        check(422, "PUT", f"{run}/impact", headers=SAME_ORIGIN, content=b"x")
        check(422, "POST", URL, headers=SAME_ORIGIN, content=b"x")
        for method, url in writes:  # no same-origin evidence
            check(403, method, url)
        for user, status in ((None, 401), (VIEWER, 403), (OTHER, 404)):
            harness.user = user
            for url in reads:
                check(status, "GET", url)
            for method, url in writes:
                check(status, method, url, headers=SAME_ORIGIN)
        harness.user = CURATOR
        # Values refused by FastAPI itself keep its usual body.
        for url, where in ((f"{run}/report.exe", ["path", "kind"]),
                           (f"{URL}?limit=0", ["query", "limit"])):
            assert check(422, "GET", url).json()["detail"][0]["loc"] == where
        monkeypatch.setattr(harness.app.state, "expression_context_samples", None)
        for url in (*reads, page_url(run_id)):
            check(503, "GET", url)


def test_explore_and_save(harness, monkeypatch):
    from src.expression_context.sample_runs.gene_map import GeneMapper

    async def mapper():
        return GeneMapper.build("synthetic", [("ITGB1", None)], [("CD29", "ITGB1")], ensembl={})

    with TestClient(harness.app) as client:
        run = upload(client)
        wait_for(client, run, "done")
        url = f"{URL}/{run}/genes"

        def post(**data):
            return client.post(url, json=data, headers=SAME_ORIGIN)

        monkeypatch.setattr(harness.app.state.expression_context_samples, "gene_mapper", mapper)
        alias = post(gene="cd29").json()["gene"]
        assert alias["symbol"] == "ITGB1" and not alias["added"]
        assert alias["rows"][0]["box"] and not alias["rows"][0]["dots"]
        found = post(gene="dll3", cohort="BLCA", action="add")
        assert found.status_code == 200, found.text
        assert found.headers["cache-control"] == "no-store"
        assert len(found.json()["gene"]["rows"]) == 3
        assert found.json()["gene"]["rows"][0]["box"]
        assert post().json()["preferences"]["genes"] == ["DLL3"]
        assert post(gene="DLL3", action="remove").status_code == 409
        assert post(gene="DLL3", action="remove", revision=1).json()["preferences"]["genes"] == []
        assert post(gene="unknown").status_code == 404
        assert post(gene="CD29", action="add", revision=2).json()["gene"]["added"]
        assert post(gene="ITGB1").json()["gene"]["added"]
        assert not post(gene="CD29", action="remove", revision=3).json()["gene"]["added"]
        assert post(gene="CD29", unexpected="private").status_code == 422
        harness.user = OTHER
        assert post().status_code == 404


def test_optional_pdf_genes(harness, monkeypatch):
    captured = []

    async def capture(svg, kind, height):
        captured.append(svg.decode())
        return b"%PDF-"

    monkeypatch.setattr(report_router, "convert", capture)
    with TestClient(harness.app) as client:
        run = upload(client)
        wait_for(client, run, "done")
        root = f"{URL}/{run}"
        gene = client.post(root + "/genes", headers=SAME_ORIGIN,
                           json={"gene": "ITGB1", "action": "add"}).json()["gene"]
        storage = harness.app.state.expression_context_samples.storage
        prefs = storage.preferences(run)
        prefs.genes.append("SYNTHETIC_ABSENT")
        storage.save_preferences(run, prefs)
        assert client.get(root + "/report.pdf?include_genes=true").status_code == 200
        assert "SYNTHETIC_ABSENT · not measured in sample" in captured[0]
        assert "renormalized" in captured[0] and "uploaded TPM" in captured[0]
        assert client.get(root + "/report.pdf").status_code == 200
        assert "Curator-added genes" in captured[0] and "Curator-added genes" not in captured[1]
        assert f"ITGB1 · {gene['tpm']} TPM" in captured[0]
        assert f"Percentile {gene['rows'][0]['percentile']} · z {gene['rows'][0]['z']}" in captured[0]


def test_custom_ranking(harness):
    with TestClient(harness.app) as client:
        run = upload(client)
        wait_for(client, run, "done")
        root = f"{URL}/{run}"
        original = client.get(root + "/report.svg").content
        controls = client.post(root + "/genes", json={}, headers=SAME_ORIGIN).json()["controls"]
        defaults = controls["defaults"]

        def rank(settings, revision=0):
            return client.post(root + "/ranking", headers=SAME_ORIGIN,
                               json={"ranking": settings, "revision": revision})

        for invalid in ({"outlier": -1}, {"lineage": 1}, {"low_z": 0},
                        {"outlier_min_z": controls["cap"] + 1}, {"max_fixed": 999}):
            assert rank(defaults | invalid).status_code == 422
        custom = defaults | dict(outlier=0, lineage=1, actionability=0)
        response = rank(custom)
        assert response.status_code == 200, response.text
        assert response.json()["comparison"]
        assert rank(None).status_code == 409
        assert b"Custom ranking" in client.get(root + "/report.svg?custom=true").content
        pdf = client.get(root + "/report.pdf?custom=true")
        assert pdf.content.startswith(b"%PDF-")
        assert pdf.headers["content-disposition"] == f'attachment; filename="rna-report-{run}-custom.pdf"'
        assert client.get(root + "/report.svg").content == original
        assert rank(None, 1).json()["preferences"]["ranking"] is None
        assert client.get(root + "/report.pdf?custom=true").status_code == 409


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_input_is_private(harness, literal):
    with TestClient(harness.app) as client:
        run = upload(client)
        wait_for(client, run, "done")
        for endpoint, template in (
            ("ranking", '{"revision":0,"ranking":{"outlier":VALUE}}'),
            ("genes", '{"gene":"private-gene","revision":VALUE}'),
        ):
            response = client.post(f"{URL}/{run}/{endpoint}", content=template.replace("VALUE", literal),
                                   headers={**SAME_ORIGIN, "Content-Type": "application/json"})
            assert response.status_code == 422
            assert response.headers["cache-control"] == "no-store"
            assert literal not in response.text and "private-gene" not in response.text
            assert response.json()["detail"]
            for error in response.json()["detail"]:
                assert not {"input", "ctx", "url"}.intersection(error)


def test_interactive_access(harness, monkeypatch):
    with TestClient(harness.app) as client:
        run = upload(client)
        wait_for(client, run, "done")
        root = f"{URL}/{run}"

        def check(expected, *, cross_origin=False):
            headers = {"Sec-Fetch-Site": "cross-site"} if cross_origin else SAME_ORIGIN
            responses = [client.post(root + "/genes", json={}, headers=headers),
                         client.post(root + "/ranking", json={"revision": 0, "ranking": None},
                                     headers=headers)]
            if not cross_origin:
                responses.append(client.get(root + "/report.pdf?custom=true&include_genes=true"))
            for response in responses:
                assert response.status_code == expected, response.url
                assert response.headers["cache-control"] == "no-store"

        for user, status in ((None, 401), (VIEWER, 403), (OTHER, 404)):
            harness.user = user
            check(status)
        harness.user = CURATOR
        check(403, cross_origin=True)
        with monkeypatch.context() as patch:
            patch.setattr(acgc_settings, "auth_enabled", False)
            check(403)
        assert client.get(URL).json()["can_view_all"] is False
        harness.user = ADMIN
        assert client.get(URL).json()["can_view_all"] is True
        harness.user = CURATOR
        assert client.delete(root, headers=SAME_ORIGIN).status_code == 204
        check(404)
