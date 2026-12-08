"""VICC GFO evidence/LLM criteria wired into the fusion-evidence job (flag-gated)."""

from __future__ import annotations

import copy
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from src import config, main
from src.models.schema import (
    EvidenceCard,
    FusionEvidenceResult,
    FusionPartnerEvidenceResult,
)
from src.pipeline import fusion_oncogenicity_evidence as gfo
from src.pipeline.fusion_context import parsed_input_from_fields
from src.pipeline.fusion_oncogenicity import RUBRIC_POINTS, RUBRIC_VERSION
from tests.test_fusion_evidence_api import _FakeRunStore

RB1_PMID = "33827698"
TUMOR = "Choroid plexus carcinoma"

# ZNF708::RB1 (pediatric choroid plexus carcinoma, GRCh37) as the fusion-annotation
# service would return it: partners on different chromosomes, in-frame junction.
ZNF708_RB1_ANNOTATION = {
    "interface": {
        "five_gene": "ZNF708",
        "three_gene": "RB1",
        "five_transcript": "ENST000001",
        "three_transcript": "ENST000002",
        "frame_status": "in-frame",
        "in_frame": True,
        "internal_stops": 3,
        "domains": [],
    },
    "resolved": {
        "genome_build": "GRCh37",
        "five": {
            "gene": "ZNF708",
            "breakpoint": {"type": "genomic", "genomic_position": 21_512_012},
            "structure": {"chrom": "19", "strand": -1, "tss_genomic": 21_580_000, "transcript_end_genomic": 21_473_000},
        },
        "three": {
            "gene": "RB1",
            "breakpoint": {"type": "genomic", "genomic_position": 49_027_129},
            "structure": {"chrom": "13", "strand": 1, "tss_genomic": 48_877_887, "transcript_end_genomic": 49_056_122},
        },
    },
    "knowledge": None,
    "warnings": [],
}


def _criterion(outcome, rationale, evidence=(), pmids=()):
    return {"outcome": outcome, "rationale": rationale, "evidence": list(evidence), "pmids": list(pmids)}


def slide_tool_output():
    """Mocked LLM output reproducing the slide itemisation for ZNF708::RB1."""
    rb1_pub = {"text": "Multiple studies report RB1 fusions.", "source_type": "peer-reviewed publication", "pmids": [RB1_PMID]}
    return {
        "criterion_1": _criterion("partner_multiple_publications", "RB1 has fusion precedent.", [rb1_pub], [RB1_PMID]),
        "criterion_2": _criterion("one", "RB1 is a 3′ partner in prior fusions."),
        "criterion_3": _criterion("one", "One junction exon has precedent."),
        "criterion_4": _criterion("one", "RB1 loss of function fits a tumor suppressor."),
        "criterion_6": _criterion("multiple_neoplasms", "RB1 fusions occur in multiple neoplasm types."),
        "criterion_8": _criterion("unknown", "Partner similarity is unknown."),
        "prior_reported_frames": {"five_prime": [], "three_prime": ["in-frame"]},
        "germline_or_normal_tissue": {"flag": False},
    }


def _partner(gene, pmids=()):
    return FusionPartnerEvidenceResult(
        gene=gene,
        has_precedent=bool(pmids),
        retrieved_count=len(pmids),
        pmids=list(pmids),
        evidence_cards=[
            EvidenceCard(pmid=pmid, title=f"{gene} fusion report", journal="Acta Neuropathol",
                         publication_types=["Journal Article"], abstract="An in-frame RB1 fusion.")
            for pmid in pmids
        ],
    )


def _evidence(fusion="ZNF708::RB1", tumor_type=TUMOR, **kwargs):
    return FusionEvidenceResult(fusion=fusion, tumor_type=tumor_type, **kwargs)


class Harness:
    def __init__(self, monkeypatch, *, tool_output=None, annotation=None, partner_pmids=None, annotation_error=None):
        self.llm_calls = []
        self.api_calls = []
        self.tool_output = slide_tool_output() if tool_output is None else tool_output
        annotation = copy.deepcopy(ZNF708_RB1_ANNOTATION if annotation is None else annotation)
        partner_pmids = {"ZNF708": [], "RB1": [RB1_PMID]} if partner_pmids is None else partner_pmids
        harness = self

        class FakeResponse:
            def raise_for_status(self):
                return None

            def json(self):
                return {"results": [{"result": annotation}]}

        class FakeAsyncClient:
            def __init__(self, *, timeout):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def post(self, url, json):
                harness.api_calls.append((url, json))
                if annotation_error is not None:
                    raise annotation_error
                return FakeResponse()

        async def fake_complete_with_tool(**kwargs):
            harness.llm_calls.append(kwargs)
            return copy.deepcopy(harness.tool_output)

        async def fake_partner(gene, tumor_type=None, agnostic=False, **_):
            return _partner(gene, partner_pmids.get(gene, []))

        monkeypatch.setattr(config.settings, "fusion_annotation_api_enabled", True)
        monkeypatch.setattr(config.settings, "fusion_annotation_api_base_url", "http://fa.test")
        monkeypatch.setattr("src.pipeline.fusion_context.httpx.AsyncClient", FakeAsyncClient)
        monkeypatch.setattr(gfo, "complete_with_tool", fake_complete_with_tool)
        monkeypatch.setattr(gfo, "retrieve_fusion_partner_evidence", fake_partner)


def _parsed(fusion="ZNF708::RB1", **fields):
    return parsed_input_from_fields(fusion, five_genomic="19:21512012", three_genomic="13:49027129", **fields)


def test_tool_schema_enumerates_rubric_outcomes():
    properties = gfo.GFO_TOOL["input_schema"]["properties"]
    for number in (1, 2, 3, 4, 6, 8):
        assert properties[f"criterion_{number}"]["properties"]["outcome"]["enum"] == list(RUBRIC_POINTS[number])
    assert "criterion_5" not in properties and "criterion_7" not in properties
    assert {"prior_reported_frames", "germline_or_normal_tissue", "qualitative_assessment"} <= set(properties)
    source_enum = properties["criterion_1"]["properties"]["evidence"]["items"]["properties"]["source_type"]["enum"]
    assert {"peer-reviewed publication", "case report", "database"} <= set(source_enum)


async def test_scored_path_reproduces_znf708_rb1_slide(monkeypatch, fake_redis):
    harness = Harness(monkeypatch)

    result = await gfo.classify_fusion_oncogenicity(_parsed(), TUMOR, _evidence())

    assert len(harness.llm_calls) == 1
    assert harness.api_calls[0][0] == "http://fa.test/api/annotate/batch"
    request_item = harness.api_calls[0][1]["fusions"][0]
    assert (request_item["five_genomic"], request_item["three_genomic"]) == ("19:21512012", "13:49027129")
    assert result.scenario == "scored"
    assert [c.points for c in result.criteria] == [1, 1, 1, 1, 1, 1, 0, 0]
    assert (result.total_points, result.classification) == (6, "Likely oncogenic")
    c1 = result.criteria[0]
    assert (c1.method, c1.pmids) == ("llm", [RB1_PMID])
    assert c1.evidence_sources[0].source_type == "peer-reviewed publication"
    assert c1.evidence == ["[peer-reviewed publication] Multiple studies report RB1 fusions."]
    assert result.criteria[4].outcome == "yes"  # frame matches RB1's reported in-frame fusions
    assert result.criteria[6].outcome == "no"  # different chromosomes: not a read-through
    assert RB1_PMID in harness.llm_calls[0]["user"]
    assert not any("Dropped PMIDs" in warning for warning in result.warnings)


async def test_qualitative_path_when_neither_partner_has_precedent(monkeypatch, fake_redis):
    output = slide_tool_output()
    for key in ("criterion_1", "criterion_2", "criterion_3", "criterion_6"):
        output[key] = _criterion("unknown", "No precedent.")
    output["criterion_1"]["pmids"] = []
    output["qualitative_assessment"] = {
        "partner_roles": "RB1 is a tumor suppressor.",
        "frame_consistency": "In-frame, but RB1 loss would be expected.",
        "read_through": "Not a read-through.",
        "oncogenic_snvs_indels": "RB1 has documented truncating mutations.",
    }
    harness = Harness(monkeypatch, tool_output=output, partner_pmids={})

    result = await gfo.classify_fusion_oncogenicity(_parsed(), TUMOR, _evidence())

    assert "Scenario 2" in harness.llm_calls[0]["user"]
    assert result.scenario == "qualitative"
    assert (result.total_points, result.classification) == (None, None)
    assert all(criterion.points == 0 for criterion in result.criteria)
    assert "RB1 is a tumor suppressor." in result.qualitative_assessment
    assert "truncating mutations" in result.qualitative_assessment


async def test_failed_evidence_lookup_defaults_to_scored_with_warning(monkeypatch, fake_redis):
    Harness(monkeypatch, partner_pmids={})

    result = await gfo.classify_fusion_oncogenicity(
        _parsed(), TUMOR, _evidence(retrieval_status="failed")
    )

    assert result.scenario == "scored"
    assert any("Scenario detection was ambiguous" in warning for warning in result.warnings)
    assert fake_redis.keys_with_prefix("fusion_gfo:") == []  # built on a failed lookup: not cached


async def test_germline_fusion_is_unscored_with_reason(monkeypatch, fake_redis):
    output = slide_tool_output()
    output["germline_or_normal_tissue"] = {"flag": True, "reason": "TFG::ADGRG7 is a germline variant in healthy individuals."}
    Harness(monkeypatch, tool_output=output)

    result = await gfo.classify_fusion_oncogenicity(_parsed("TFG::ADGRG7"), TUMOR, _evidence("TFG::ADGRG7"))

    assert result.scenario == "unscored"
    assert (result.total_points, result.classification) == (None, None)
    assert "Germline or normal-tissue fusion" in result.unscored_reason
    assert "healthy individuals" in result.unscored_reason


async def test_hallucinated_pmid_is_dropped_with_warning(monkeypatch, fake_redis):
    output = slide_tool_output()
    output["criterion_1"]["pmids"] = [RB1_PMID, "99999999"]
    output["criterion_1"]["evidence"][0]["pmids"] = ["PMID:99999999", RB1_PMID]
    Harness(monkeypatch, tool_output=output)

    result = await gfo.classify_fusion_oncogenicity(_parsed(), TUMOR, _evidence())

    c1 = result.criteria[0]
    assert c1.pmids == [RB1_PMID]
    assert c1.evidence_sources[0].pmids == [RB1_PMID]
    assert any("Dropped PMIDs" in warning and "99999999" in warning for warning in result.warnings)
    assert (result.total_points, result.classification) == (6, "Likely oncogenic")


async def test_missing_tumor_type_forces_criterion_6_unknown(monkeypatch, fake_redis):
    Harness(monkeypatch)

    result = await gfo.classify_fusion_oncogenicity(_parsed(), None, _evidence(tumor_type=None))

    assert result.criteria[5].outcome == "unknown"
    assert result.total_points == 5


async def test_annotation_api_failure_is_fail_soft_and_not_cached(monkeypatch, fake_redis):
    harness = Harness(monkeypatch, annotation_error=httpx.ConnectError("boom"))

    first = await gfo.classify_fusion_oncogenicity(_parsed(), TUMOR, _evidence())
    second = await gfo.classify_fusion_oncogenicity(_parsed(), TUMOR, _evidence())

    assert first.scenario == "unscored"
    assert "fusion-annotation service lookup failed" in first.unscored_reason
    assert second == first
    assert len(harness.api_calls) == 2  # retried, not served from cache
    assert harness.llm_calls == []
    assert fake_redis.keys_with_prefix("fusion_gfo:") == []


async def test_annotation_api_disabled_returns_unscored_reason(monkeypatch, fake_redis):
    harness = Harness(monkeypatch)
    monkeypatch.setattr(config.settings, "fusion_annotation_api_enabled", False)

    result = await gfo.classify_fusion_oncogenicity(_parsed(), TUMOR, _evidence())

    assert result.scenario == "unscored"
    assert "requires the fusion-annotation API" in result.unscored_reason
    assert harness.api_calls == [] and harness.llm_calls == []


async def test_cache_key_includes_versions_and_result_is_cached(monkeypatch, fake_redis):
    harness = Harness(monkeypatch)
    parsed = _parsed()

    key = gfo.fusion_oncogenicity_cache_key(parsed, TUMOR)
    assert RUBRIC_VERSION in key and config.FUSION_GFO_PROMPT_VERSION in key
    assert gfo.fusion_oncogenicity_cache_key(parsed, "  choroid PLEXUS carcinoma ") == key
    assert gfo.fusion_oncogenicity_cache_key(_parsed(five_exon=3), TUMOR) != key
    with monkeypatch.context() as patched:
        patched.setattr(gfo, "FUSION_GFO_PROMPT_VERSION", "gfo-evidence-test")
        assert gfo.fusion_oncogenicity_cache_key(parsed, TUMOR) != key
        patched.setattr(gfo, "RUBRIC_VERSION", "rubric-test")
        assert "rubric-test" in gfo.fusion_oncogenicity_cache_key(parsed, TUMOR)
    assert gfo.fusion_oncogenicity_cache_key(parsed, TUMOR) == key

    first = await gfo.classify_fusion_oncogenicity(parsed, TUMOR, _evidence())
    second = await gfo.classify_fusion_oncogenicity(parsed, TUMOR, _evidence())
    assert first == second
    assert len(harness.llm_calls) == 1
    assert fake_redis.keys_with_prefix("fusion_gfo:") == [key]


def test_flag_off_payload_has_no_oncogenicity_key():
    payload = _evidence().model_dump()
    assert "oncogenicity" not in payload
    assert "oncogenicity" not in json.loads(_evidence().model_dump_json())


# --- Fusion-evidence job API ---------------------------------------------------


def _run_job(monkeypatch, fusions, run_store):
    async def fake_retrieve_fusion_evidence(fusion, tumor_type=None, force_refresh=False):
        return _evidence(fusion, tumor_type, retrieved_count=1, pmids=[RB1_PMID], interpretation="ok")

    monkeypatch.setattr(main, "retrieve_fusion_evidence", fake_retrieve_fusion_evidence)
    monkeypatch.setattr(main.settings, "fusion_evidence_concurrency", 1)
    monkeypatch.setattr(main.app.state, "run_store", run_store, raising=False)
    client = TestClient(main.app)
    response = client.post("/v1/fusion-evidence/jobs", json={"fusions": fusions, "run_id": "run-gfo"})
    assert response.status_code == 200
    status_url = response.json()["status_url"]
    payload = None
    for _ in range(200):
        payload = client.get(status_url).json()
        if payload["status"] in ("complete", "failed"):
            break
        time.sleep(0.01)
    assert payload is not None and payload["status"] == "complete", payload
    return payload


def test_job_flag_off_output_unchanged(monkeypatch, fake_redis):
    main._fusion_evidence_jobs.clear_local()
    monkeypatch.setattr(main.settings, "fusion_gfo_scoring_enabled", False)

    async def must_not_run(*args, **kwargs):
        raise AssertionError("GFO scoring ran with the flag off")

    monkeypatch.setattr(main, "classify_fusion_oncogenicity", must_not_run)

    store = _FakeRunStore({"run_id": "run-gfo", "annotations": [], "fusion_evidence": []})
    payload = _run_job(monkeypatch, [{"fusion": "ZNF708::RB1", "tumor_type": TUMOR}], store)

    item = payload["fusion_evidence"][0]
    expected = _evidence(retrieved_count=1, pmids=[RB1_PMID], interpretation="ok").model_dump()
    assert "oncogenicity" not in item
    assert item == expected
    assert store.updated_runs[-1][1]["fusion_evidence"] == [expected]
    main._fusion_evidence_jobs.clear_local()


def test_job_response_contains_oncogenicity_block(monkeypatch, fake_redis):
    main._fusion_evidence_jobs.clear_local()
    monkeypatch.setattr(main.settings, "fusion_gfo_scoring_enabled", True)
    harness = Harness(monkeypatch)

    store = _FakeRunStore({"run_id": "run-gfo", "annotations": [], "fusion_evidence": []})
    payload = _run_job(monkeypatch, [{
        "fusion": "ZNF708::RB1",
        "tumor_type": TUMOR,
        "five_genomic": "19:21512012",
        "three_genomic": "13:49027129",
    }], store)

    oncogenicity = payload["fusion_evidence"][0]["oncogenicity"]
    assert oncogenicity["scenario"] == "scored"
    assert oncogenicity["total_points"] == 6
    assert oncogenicity["classification"] == "Likely oncogenic"
    assert oncogenicity["rubric_version"] == RUBRIC_VERSION
    assert [c["number"] for c in oncogenicity["criteria"]] == list(range(1, 9))
    assert harness.api_calls[0][1]["fusions"][0]["three_genomic"] == "13:49027129"
    # Existing evidence fields are untouched.
    assert payload["fusion_evidence"][0]["well_supported"] is False
    assert payload["fusion_evidence"][0]["pmids"] == [RB1_PMID]
    # Persisted onto the run's result_json, so the run endpoints return it too.
    persisted = store.updated_runs[-1][1]["fusion_evidence"][0]["oncogenicity"]
    assert persisted == oncogenicity
    main._fusion_evidence_jobs.clear_local()


def test_oncogenicity_round_trips_through_persisted_payload():
    classification = gfo.unscored("Example reason.")
    stored = _evidence(oncogenicity=classification).model_dump()
    restored = FusionEvidenceResult(**json.loads(json.dumps(stored)))
    assert restored.oncogenicity == classification


@pytest.mark.parametrize("flag", [False, True])
def test_merge_fusion_evidence_keeps_oncogenicity(flag):
    item = _evidence(oncogenicity=gfo.unscored("Example reason.") if flag else None).model_dump()
    merged = main._merge_fusion_evidence([], [item])
    assert ("oncogenicity" in merged[0]) is flag
