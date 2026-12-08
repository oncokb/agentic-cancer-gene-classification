"""Deterministic scoring for the draft VICC Gene Fusion Oncogenicity rubric."""

from collections.abc import Iterable, Mapping
from typing import Any

from src.config import settings
from src.models.schema import (
    FusionOncogenicityClass,
    FusionOncogenicityClassification,
    FusionOncogenicityCriterion,
    FusionOncogenicityScenario,
)

RUBRIC_VERSION = "vicc-gfo-draft@fusion-annotation-7e65eb3"

RUBRIC_POINTS: dict[int, dict[str, float]] = {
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

_CRITERIA = {
    1: ("precedent", "Genes previously described in fusions"),
    2: ("orientation", "Previously described partner orientation"),
    3: ("junction_exons", "Previously described junction exons"),
    4: ("consequence", "Consequence consistent with partner function"),
    5: ("frame", "Reading frame matches at least one partner"),
    6: ("neoplasm", "Fusion or partner described in this neoplasm"),
    7: ("read_through", "Genes adjacent and transcribed in the same direction"),
    8: ("partner_similarity", "Novel partner functionally similar to known partners"),
}

_INTERNAL_STOPS_WARNING = "Criterion 5 ignores interface.internal_stops because the upstream value is unreliable."
_REVERSED_ORDER_WARNING = "Criterion 7 is ambiguous because the 3′ partner is upstream of the 5′ partner."
_READTHROUGH_RATIONALE = (
    "The panel has no formal definition of adjacent. The 200 kb default cutoff is provisional "
    "and arbitrary. The exponential decay beyond the cutoff is ACGC’s adjustment."
)


def _criterion(
    number: int,
    outcome: str,
    rationale: str,
    inputs: dict[str, Any] | None = None,
    *,
    adjusted_points: float | None = None,
) -> FusionOncogenicityCriterion:
    code, label = _CRITERIA[number]
    rubric_points = RUBRIC_POINTS[number][outcome]
    strict_points = None
    points = rubric_points
    if adjusted_points is not None:
        # The strict rule outside the cutoff scores No even if the decay still scores Yes.
        points = adjusted_points
        strict_points = RUBRIC_POINTS[number]["no"]
    return FusionOncogenicityCriterion(
        number=number,
        code=code,
        label=label,
        outcome=outcome,
        points=points,
        strict_points=strict_points,
        method="deterministic",
        rationale=rationale,
        inputs=inputs or {},
    )


def _score_frame(annotation: Mapping[str, Any]) -> FusionOncogenicityCriterion:
    interface = annotation.get("interface") or {}
    frame_status = interface.get("frame_status")
    in_frame = interface.get("in_frame")
    outcome = "unknown"
    if in_frame is not None:
        if frame_status == "in-frame":
            outcome = "yes"
        elif frame_status in ("out-of-frame", "frameshift-truncating"):
            outcome = "no"
    return _criterion(
        5,
        outcome,
        "The annotation did not resolve the reading frame."
        if outcome == "unknown"
        else f"The annotation reports a frame status of {frame_status}.",
        {"frame_status": frame_status, "in_frame": in_frame},
    )


def _score_read_through(
    annotation: Mapping[str, Any], warnings: list[str]
) -> FusionOncogenicityCriterion:
    resolved = annotation.get("resolved") or {}
    five = (resolved.get("five") or {}).get("structure") or {}
    three = (resolved.get("three") or {}).get("structure") or {}
    cutoff = settings.fusion_gfo_readthrough_cutoff_bp
    half_life = settings.fusion_gfo_readthrough_half_life_bp
    inputs = {
        "cutoff_bp": cutoff,
        "half_life_bp": half_life,
        "distance_bp": None,
        "chrom": five.get("chrom") if five.get("chrom") == three.get("chrom") else None,
        "strand": five.get("strand") if five.get("strand") == three.get("strand") else None,
    }
    outcome = "unknown"
    rationale = "A partner transcript structure or chromosome is missing."
    adjusted_points = None

    if five.get("chrom") and three.get("chrom"):
        strand = inputs["strand"]
        five_tss = five.get("tss_genomic")
        three_tss = three.get("tss_genomic")
        five_end = five.get("transcript_end_genomic")
        if five["chrom"] != three["chrom"]:
            outcome, rationale = "no", "The partners are on different chromosomes."
        elif five.get("strand") in (1, -1) and three.get("strand") == -five["strand"]:
            outcome, rationale = "no", "The partners are on opposite strands."
        elif strand not in (1, -1) or five_tss is None or three_tss is None:
            rationale = "A partner strand or transcription start site is missing."
        elif strand * (three_tss - five_tss) < 0:
            warnings.append(_REVERSED_ORDER_WARNING)
            outcome, rationale = "ambiguous", _REVERSED_ORDER_WARNING
        elif five_end is None:
            rationale = "The 5′ partner transcript end is missing."
        else:
            distance = max(0, strand * (three_tss - five_end))
            inputs["distance_bp"] = distance
            rationale = f"The partners are in transcription order with a gap of {distance:,} bp."
            outcome = "yes"
            if distance > cutoff:
                decayed = RUBRIC_POINTS[7]["yes"] * 2 ** (-(distance - cutoff) / half_life)
                if abs(decayed) >= 0.05:
                    adjusted_points = decayed
                else:
                    outcome = "no"
                    rationale += " The decayed penalty is below 0.05 points."

    return _criterion(
        7, outcome, f"{rationale} {_READTHROUGH_RATIONALE}", inputs, adjusted_points=adjusted_points
    )


def score_criteria(criteria: Iterable[FusionOncogenicityCriterion]) -> float:
    return sum((criterion.points for criterion in criteria), start=0.0)


def classify(total: float) -> FusionOncogenicityClass:
    """Extend the draft's integer bands continuously for criterion 7's fractional decay."""
    if total >= 10:
        return "Oncogenic"
    if total >= 6:
        return "Likely oncogenic"
    if total >= 0:
        return "VUS"
    if total > -7:
        return "Likely benign"
    return "Benign"


def assemble_classification(
    annotation: Mapping[str, Any],
    *,
    pre_evaluated_criteria: Iterable[FusionOncogenicityCriterion] = (),
    scenario: FusionOncogenicityScenario = "scored",
    qualitative_assessment: str | None = None,
    unscored_reason: str | None = None,
) -> FusionOncogenicityClassification:
    """Assemble deterministic and previously evaluated criteria for the selected scenario."""
    if scenario == "unscored" and not unscored_reason:
        raise ValueError("The unscored scenario requires a reason")

    by_number: dict[int, FusionOncogenicityCriterion] = {}
    for criterion in pre_evaluated_criteria:
        number = criterion.number
        if number in (5, 7) or number in by_number:
            raise ValueError(f"Criterion {number} is deterministic or was already supplied")
        if criterion.points != RUBRIC_POINTS[number][criterion.outcome]:
            raise ValueError(f"Criterion {number} points must match the rubric")
        by_number[number] = criterion

    warnings = [*(annotation.get("warnings") or []), _INTERNAL_STOPS_WARNING]
    by_number[5] = _score_frame(annotation)
    by_number[7] = _score_read_through(annotation, warnings)
    criteria = [
        by_number[number]
        if number in by_number
        else _criterion(number, "unknown", "No evaluation was supplied.")
        for number in RUBRIC_POINTS
    ]
    total = score_criteria(criteria) if scenario == "scored" else None
    return FusionOncogenicityClassification(
        scenario=scenario,
        total_points=total,
        classification=classify(total) if total is not None else None,
        criteria=criteria,
        qualitative_assessment=qualitative_assessment,
        unscored_reason=unscored_reason,
        evidence_gaps=[criterion.label for criterion in criteria if criterion.outcome == "unknown"],
        rubric_version=RUBRIC_VERSION,
        warnings=warnings,
    )
