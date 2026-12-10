import pytest
from pydantic import ValidationError

from src.models.schema import FusionOncogenicityCriterion
from src.pipeline.fusion_oncogenicity import (
    RUBRIC_POINTS,
    RUBRIC_VERSION,
    ReportedFrame,
    assemble_classification,
    classify,
    evaluate_frame_match,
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
    ("observed", "prior_frames", "outcome", "points"),
    [
        ("in-frame", {"GENE5": {"in-frame"}}, "yes", 1),
        ("in-frame", {"GENE5": {"out-of-frame"}, "GENE3": {"in-frame"}}, "yes", 1),
        ("in-frame", {"GENE5": {"out-of-frame"}}, "no", -1),
        ("out-of-frame", {"GENE3": {"out-of-frame"}}, "yes", 1),
        ("frameshift-truncating", {"GENE3": {"out-of-frame", "in-frame"}}, "yes", 1),
        ("frameshift-truncating", {"GENE3": {"in-frame"}}, "no", -1),
        ("unknown", {"GENE3": {"in-frame"}}, "unknown", 0),
        (None, {"GENE3": {"in-frame"}}, "unknown", 0),
        ("in-frame", {}, "unknown", 0),
        ("in-frame", {"GENE3": set()}, "unknown", 0),
    ],
)
def test_frame_match(observed, prior_frames, outcome, points):
    criterion = evaluate_frame_match(observed, prior_frames)
    assert (criterion.outcome, criterion.points, criterion.method) == (outcome, points, "evidence")
    assert criterion.inputs["observed_frame_status"] == observed
    assert criterion.inputs["prior_frames_by_partner"] == {
        partner: sorted(frames) for partner, frames in prior_frames.items() if frames
    }
    assert f"Observed frame: {observed or 'unknown'}" in criterion.rationale
    for partner, frames in prior_frames.items():
        if frames:
            assert f"{partner}: {', '.join(sorted(frames))}" in criterion.rationale


def test_frameshift_truncating_prior_matches_out_of_frame():
    result = evaluate_frame_match(
        "out-of-frame", {"GENE3": {"frameshift-truncating", "out-of-frame"}}
    )
    assert (result.outcome, result.points) == ("yes", 1)
    assert result.inputs["prior_frames_by_partner"] == {"GENE3": ["out-of-frame"]}


@pytest.mark.parametrize(
    ("observed", "priors", "error"),
    [
        ("invalid", {}, "Invalid observed frame status"),
        (["in-frame"], {}, "Invalid observed frame status"),
        ("in-frame", {"GENE3": {"in-frame", "invalid"}}, "Invalid prior frame status for GENE3"),
        ("unknown", {"GENE3": {"unknown"}}, "Invalid prior frame status for GENE3"),
    ],
)
def test_frame_match_rejects_invalid_values(observed, priors, error):
    with pytest.raises(ValueError, match=error):
        evaluate_frame_match(observed, priors)


def test_frame_assembly_uses_frame_status_and_ignores_internal_stops():
    annotation = annotation_payload()
    result = assemble_classification(annotation, prior_frames_by_partner={"GENE3": {"in-frame"}})
    criterion = result.criteria[4]
    assert criterion == evaluate_frame_match("in-frame", {"GENE3": {"in-frame"}})
    assert "internal_stops" not in criterion.inputs
    assert any("internal_stops" in warning for warning in result.warnings)
    assert annotation["warnings"][0] in result.warnings


@pytest.mark.parametrize("observed", ["unexpected", ["in-frame"]])
def test_frame_assembly_warns_about_unexpected_observed_status(observed):
    annotation = annotation_payload()
    annotation["interface"]["frame_status"] = observed
    result = assemble_classification(annotation, prior_frames_by_partner={"GENE3": {"in-frame"}})
    criterion = result.criteria[4]
    assert (criterion.outcome, criterion.points) == ("unknown", 0)
    assert criterion.inputs["observed_frame_status"] == observed
    assert any(f"unexpected observed frame status {observed!r}" in warning for warning in result.warnings)


def test_frame_assembly_rejects_invalid_prior_even_with_unexpected_observed_status():
    annotation = annotation_payload()
    annotation["interface"]["frame_status"] = "unexpected"
    invalid_priors = {"GENE3": {"unknown"}}
    with pytest.raises(ValueError, match="Invalid prior frame status"):
        assemble_classification(annotation, prior_frames_by_partner=invalid_priors)  # type: ignore[arg-type]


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


def test_read_through_requires_five_prime_transcript_end():
    annotation = annotation_payload()
    del annotation["resolved"]["five"]["structure"]["transcript_end_genomic"]
    criterion = assemble_classification(annotation).criteria[6]
    assert (criterion.outcome, criterion.points) == ("unknown", 0)
    assert criterion.inputs["distance_bp"] is None
    assert "transcript end is missing" in criterion.rationale


def test_reversed_read_through_order_is_ambiguous_without_five_prime_end():
    annotation = annotation_payload()
    resolved = annotation["resolved"]
    five = resolved["five"]["structure"]
    del five["transcript_end_genomic"]
    resolved["three"]["structure"]["tss_genomic"] = five["tss_genomic"] - 1
    result = assemble_classification(annotation)
    criterion = result.criteria[6]
    assert (criterion.outcome, criterion.points) == ("ambiguous", 0)
    assert criterion.inputs["distance_bp"] is None
    assert any("3′ partner is upstream" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    ("five_chrom", "three_chrom", "normalized"),
    [
        ("chr12", "12", "12"),
        ("X", "ChRx", "X"),
        (12, "chr12", "12"),
        ("chrM", "MT", "MT"),
        ("M", "chrMT", "MT"),
    ],
)
def test_read_through_normalizes_chromosome_names(five_chrom, three_chrom, normalized):
    annotation = annotation_payload(distance=150_000)
    annotation["resolved"]["five"]["structure"]["chrom"] = five_chrom
    annotation["resolved"]["three"]["structure"]["chrom"] = three_chrom
    criterion = assemble_classification(annotation).criteria[6]
    assert (criterion.outcome, criterion.points) == ("yes", -4)
    assert criterion.inputs["chrom"] == normalized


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
    assert "cutoff of 100,000 bp" in criterion.rationale
    assert "half-life of 50,000 bp" in criterion.rationale


@pytest.mark.parametrize(
    ("scenario", "metadata"),
    [
        ("qualitative", {"qualitative_assessment": "Neither partner has fusion precedent."}),
        ("unscored", {"unscored_reason": "Observed in normal tissue."}),
    ],
)
def test_scenarios_without_a_score(scenario, metadata):
    precedent = reported_criterion(1, "pair_multiple_publications", "Two studies report the pair.")
    result = assemble_classification(
        annotation_payload(distance=400_000),
        scenario=scenario,
        pre_evaluated_criteria=[precedent],
        prior_frames_by_partner={"GENE3": {"in-frame"}},
        **metadata,
    )
    assert result.scenario == scenario
    assert result.total_points is None
    assert result.classification is None
    assert "confidence" not in result.model_dump()
    assert result.rubric_version == RUBRIC_VERSION
    assert [criterion.points for criterion in result.criteria] == [0] * 8
    assert [c.inputs["informational_points"] for c in result.criteria] == [2, 0, 0, 0, 1, 0, -2, 0]
    assert all(criterion.strict_points is None for criterion in result.criteria)
    assert result.criteria[6].inputs["informational_strict_points"] == 0
    assert "informational_strict_points" not in result.criteria[4].inputs
    assert result.criteria[6].outcome == "yes"
    assert precedent.points == 2
    assert "informational_points" not in precedent.inputs
    for field, value in metadata.items():
        assert getattr(result, field) == value


@pytest.mark.parametrize("assessment", [None, "", "   "])
def test_qualitative_scenario_requires_an_assessment(assessment):
    with pytest.raises(ValueError, match="requires a qualitative assessment"):
        assemble_classification({}, scenario="qualitative", qualitative_assessment=assessment)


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
    assert result.total_points == score_criteria(result.criteria) == 0
    assert result.classification == "VUS"
    unknowns = [criterion for criterion in result.criteria if criterion.outcome == "unknown"]
    assert [criterion.number for criterion in unknowns] == [2, 3, 4, 5, 6, 8]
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


def reported_criterion(number, outcome, rationale):
    return FusionOncogenicityCriterion(
        number=number,
        code=f"criterion_{number}",
        label=f"Criterion {number}",
        outcome=outcome,
        points=RUBRIC_POINTS[number][outcome],
        method="evidence",
        rationale=rationale,
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_precedent_uses_highest_applicable_tier(reverse):
    tiers = [
        reported_criterion(1, "partner_case_report_or_database", "A partner is in a database."),
        reported_criterion(1, "pair_case_report_or_database", "The pair has a case report."),
        reported_criterion(1, "pair_multiple_publications", "Multiple studies report the pair."),
    ]
    result = assemble_classification({}, pre_evaluated_criteria=reversed(tiers) if reverse else tiers)
    assert result.criteria[0] == tiers[-1]


@pytest.mark.parametrize("reverse", [False, True])
def test_precedent_ties_follow_rubric_table_order(reverse):
    tiers = [
        reported_criterion(1, "pair_case_report_or_database", "The pair has a case report."),
        reported_criterion(1, "partner_multiple_publications", "A partner has multiple publications."),
    ]
    result = assemble_classification({}, pre_evaluated_criteria=reversed(tiers) if reverse else tiers)
    assert result.criteria[0] == tiers[0]


def test_znf708_rb1_slide_example():
    # Pediatric choroid plexus carcinoma, GRCh37. PMID 33827698 reports an in-frame RB1 fusion.
    annotation = annotation_payload()
    annotation["interface"].update(five_gene="ZNF708", three_gene="RB1")
    resolved = annotation["resolved"]
    resolved["genome_build"] = "GRCh37"
    for side, gene, chrom, breakpoint in [
        ("five", "ZNF708", "19", 21_512_012),
        ("three", "RB1", "13", 49_027_129),
    ]:
        resolved[side].update(gene=gene, breakpoint={"type": "genomic", "genomic_position": breakpoint})
        resolved[side]["structure"] = {"chrom": chrom}

    priors: dict[str, set[ReportedFrame]] = {"RB1": {"in-frame"}}
    criteria = [
        reported_criterion(1, "partner_case_report_or_database", "ZNF708 is database-only."),
        reported_criterion(1, "partner_multiple_publications", "Multiple studies report RB1 fusions."),
        reported_criterion(2, "one", "RB1 has precedent in this orientation."),
        reported_criterion(3, "one", "One junction exon has precedent."),
        reported_criterion(4, "one", "The consequence fits one partner."),
        reported_criterion(6, "multiple_neoplasms", "RB1 fusions occur in multiple neoplasm types."),
        reported_criterion(8, "unknown", "Partner similarity is unknown."),
    ]
    result = assemble_classification(
        annotation, pre_evaluated_criteria=criteria, prior_frames_by_partner=priors
    )
    assert result.criteria[0] == criteria[1]
    assert result.criteria[4] == evaluate_frame_match("in-frame", priors)
    assert result.criteria[4].outcome == "yes"
    assert (result.criteria[6].outcome, result.criteria[6].method) == ("no", "deterministic")
    assert [criterion.points for criterion in result.criteria] == [1, 1, 1, 1, 1, 1, 0, 0]
    assert (result.total_points, result.classification) == (6, "Likely oncogenic")


def test_med14_hoxa9_slide_example():
    # B-ALL. The itemization beyond criteria 1 and 2 is illustrative.
    annotation = annotation_payload()
    annotation["interface"].update(five_gene="MED14", three_gene="HOXA9")
    annotation["resolved"]["five"]["structure"]["chrom"] = "X"
    annotation["resolved"]["three"]["structure"]["chrom"] = "7"
    criteria = [
        reported_criterion(1, "pair_multiple_publications", "Multiple studies report the pair."),
        reported_criterion(2, "both", "Both partners have precedent in their respective orientations."),
        reported_criterion(3, "both", "Both junction exons have precedent."),
        reported_criterion(4, "one", "The consequence fits one partner."),
        reported_criterion(6, "multiple_neoplasms", "The pair has been reported across neoplasms."),
    ]
    result = assemble_classification(
        annotation,
        pre_evaluated_criteria=criteria,
        prior_frames_by_partner={"HOXA9": {"in-frame"}},
    )
    assert [criterion.points for criterion in result.criteria] == [2, 2, 2, 1, 1, 1, 0, 0]
    assert result.total_points == 9
    assert result.classification == classify(9) == "Likely oncogenic"
