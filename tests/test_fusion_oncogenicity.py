import pytest
from pydantic import ValidationError

from src.models.schema import FusionOncogenicityCriterion
from src.pipeline.fusion_oncogenicity import (
    RUBRIC_POINTS,
    RUBRIC_VERSION,
    assemble_classification,
    classify,
    score_criteria,
)


def annotation_payload(strand=1, distance=200_000):
    five_tss = 30_000_000
    five_end = five_tss + strand * 50_000
    three_tss = five_end + strand * distance
    return {
        "interface": {
            "five_gene": "GENE5",
            "three_gene": "GENE3",
            "five_transcript": "ENST000001",
            "three_transcript": "ENST000002",
            "frame_status": "in-frame",
            "in_frame": True,
            "internal_stops": 3,
            "domains": [],
        },
        "resolved": {
            "five": {
                "structure": {
                    "chrom": "12",
                    "strand": strand,
                    "tss_genomic": five_tss,
                    "transcript_end_genomic": five_end,
                },
            },
            "three": {
                "structure": {
                    "chrom": "12",
                    "strand": strand,
                    "tss_genomic": three_tss,
                    "transcript_end_genomic": three_tss + strand * 20_000,
                },
            },
        },
        "knowledge": None,
        "warnings": ["Example annotation warning."],
    }


def test_points_table_matches_draft_rubric():
    assert RUBRIC_POINTS == {
        1: {
            "pair_multiple_publications": 2,
            "pair_case_report_or_database": 1,
            "partner_multiple_publications": 1,
            "partner_case_report_or_database": 0,
            "unknown": 0,
        },
        2: {"both": 2, "one": 1, "neither": -2, "unknown": 0},
        3: {"both": 2, "one": 1, "neither": 0, "unknown": 0},
        4: {"both": 2, "one": 1, "unknown": 0, "neither": -2},
        5: {"yes": 1, "unknown": 0, "no": -1},
        6: {"restricted_to_entity": 2, "multiple_neoplasms": 1, "unknown": 0, "no": 0},
        7: {"yes": -4, "no": 0, "unknown": 0, "ambiguous": 0},
        8: {"yes": 1, "unknown": 0, "n/a": 0, "no": 0},
    }


@pytest.mark.parametrize(
    ("total", "expected"),
    [
        (10, "Oncogenic"),
        (9.99, "Likely oncogenic"),
        (6, "Likely oncogenic"),
        (5.99, "VUS"),
        (0, "VUS"),
        (-0.01, "Likely benign"),
        (-6.99, "Likely benign"),
        (-7, "Benign"),
    ],
)
def test_class_thresholds(total, expected):
    assert classify(total) == expected


@pytest.mark.parametrize(
    ("interface", "outcome", "points"),
    [
        ({"frame_status": "in-frame", "in_frame": True}, "yes", 1),
        ({"frame_status": "out-of-frame", "in_frame": False}, "no", -1),
        ({"frame_status": "frameshift-truncating", "in_frame": False}, "no", -1),
        ({"frame_status": "unknown", "in_frame": True}, "unknown", 0),
        ({"in_frame": True}, "unknown", 0),
        ({"frame_status": "in-frame", "in_frame": None}, "unknown", 0),
        (None, "unknown", 0),
    ],
)
def test_frame(interface, outcome, points):
    annotation = annotation_payload()
    annotation["interface"] = (
        {**annotation["interface"], **interface} if interface and "frame_status" in interface
        else interface
    )
    result = assemble_classification(annotation)
    criterion = result.criteria[4]
    assert (criterion.outcome, criterion.points) == (outcome, points)
    assert "internal_stops" not in criterion.inputs
    assert any("internal_stops" in warning for warning in result.warnings)
    assert annotation["warnings"][0] in result.warnings


@pytest.mark.parametrize("strand", [1, -1])
@pytest.mark.parametrize(
    ("distance", "points", "outcome", "strict_points"),
    [
        (-100, -4, "yes", None),
        (0, -4, "yes", None),
        (150_000, -4, "yes", None),
        (200_000, -4, "yes", None),
        (201_000, -3.986161, "yes", 0),
        (400_000, -2, "yes", 0),
        (600_000, -1, "yes", 0),
        (5_000_000, 0, "no", None),
    ],
)
def test_read_through_distance(strand, distance, points, outcome, strict_points):
    result = assemble_classification(annotation_payload(strand, distance))
    criterion = result.criteria[6]
    assert criterion.points == pytest.approx(points, abs=1e-6)
    assert criterion.outcome == outcome
    assert criterion.strict_points == strict_points
    assert criterion.inputs == {
        "cutoff_bp": 200_000,
        "half_life_bp": 200_000,
        "distance_bp": max(0, distance),
        "chrom": "12",
        "strand": strand,
    }
    assert "no formal definition" in criterion.rationale
    assert "arbitrary" in criterion.rationale
    assert "ACGC" in criterion.rationale


@pytest.mark.parametrize("strand", [1, -1])
@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        (None, "unknown"),
        ({"chrom": None}, "unknown"),
        ({"chrom": "13"}, "no"),
        ({"strand": None}, "unknown"),
        ({"tss_genomic": None}, "unknown"),
        ({"strand": "opposite"}, "no"),
        ({"tss_genomic": "upstream"}, "ambiguous"),
    ],
)
def test_read_through_without_distance(strand, change, outcome):
    annotation = annotation_payload(strand)
    resolved = annotation["resolved"]
    if change is None:
        del resolved["three"]["structure"]
    elif change.get("strand") == "opposite":
        resolved["three"]["structure"]["strand"] = -strand
    elif change.get("tss_genomic") == "upstream":
        resolved["three"]["structure"]["tss_genomic"] = (
            resolved["five"]["structure"]["tss_genomic"] - strand
        )
    else:
        resolved["three"]["structure"].update(change)

    result = assemble_classification(annotation)
    criterion = result.criteria[6]
    assert (criterion.outcome, criterion.points, criterion.strict_points) == (outcome, 0, None)
    assert criterion.inputs["distance_bp"] is None
    assert any("ambiguous" in warning for warning in result.warnings) == (outcome == "ambiguous")


def test_read_through_continuity_at_cutoff():
    def points(distance):
        return assemble_classification(annotation_payload(distance=distance)).criteria[6].points

    assert points(199_999) == points(200_000) == -4
    assert 0 < points(200_001) - points(200_000) < 0.00002


def test_read_through_uses_configured_cutoff_and_half_life(monkeypatch):
    from src.config import settings

    monkeypatch.setattr(settings, "fusion_gfo_readthrough_cutoff_bp", 100_000)
    monkeypatch.setattr(settings, "fusion_gfo_readthrough_half_life_bp", 50_000)
    criterion = assemble_classification(annotation_payload(distance=150_000)).criteria[6]
    assert (criterion.points, criterion.strict_points) == (-2, 0)
    assert criterion.inputs["cutoff_bp"] == 100_000
    assert criterion.inputs["half_life_bp"] == 50_000


@pytest.mark.parametrize(
    ("scenario", "metadata"),
    [
        ("qualitative", {"qualitative_assessment": "Neither partner has fusion precedent."}),
        ("unscored", {"unscored_reason": "Observed in normal tissue."}),
    ],
)
def test_scenarios_without_a_score(scenario, metadata):
    result = assemble_classification(annotation_payload(), scenario=scenario, **metadata)
    assert result.scenario == scenario
    assert result.total_points is None
    assert result.classification is None
    assert result.confidence is None
    assert result.rubric_version == RUBRIC_VERSION
    for field, value in metadata.items():
        assert getattr(result, field) == value


def test_pre_evaluated_criteria_and_evidence_gaps():
    precedent = FusionOncogenicityCriterion(
        number=1,
        code="precedent",
        label="Genes previously described in fusions",
        outcome="pair_multiple_publications",
        points=2,
        method="evidence",
        rationale="Two studies report the pair.",
        evidence=["Study A", "Study B"],
    )
    result = assemble_classification(
        annotation_payload(distance=400_000), pre_evaluated_criteria=[precedent]
    )
    assert result.criteria[0] == precedent
    assert result.total_points == score_criteria(result.criteria) == 1
    assert result.classification == "VUS"
    unknowns = [criterion for criterion in result.criteria if criterion.outcome == "unknown"]
    assert [criterion.number for criterion in unknowns] == [2, 3, 4, 6, 8]
    assert all(criterion.points == 0 for criterion in unknowns)
    assert result.evidence_gaps == [criterion.label for criterion in unknowns]


def test_missing_annotation_lists_all_eight_evidence_gaps():
    result = assemble_classification({})
    assert all(criterion.outcome == "unknown" for criterion in result.criteria)
    assert result.evidence_gaps == [criterion.label for criterion in result.criteria]
    assert result.total_points == 0


def test_criterion_rejects_outcomes_from_another_criterion():
    with pytest.raises(ValidationError, match="Invalid outcome"):
        FusionOncogenicityCriterion(
            number=5, code="frame", label="Frame", outcome="both", points=2,
            method="deterministic", rationale="Example",
        )
