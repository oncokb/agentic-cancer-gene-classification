"""Score fusions using the draft rubric from the VICC GFO workgroup presentation, 2026-12-04."""

from collections.abc import Iterable, Mapping
from typing import Any, Literal

from src.config import settings
from src.models.schema import (
    FusionOncogenicityClass,
    FusionOncogenicityClassification,
    FusionOncogenicityCriterion,
    FusionOncogenicityScenario,
)

RUBRIC_VERSION = "vicc-gfo-draft-2026-12-04@fusion-annotation-7e65eb3"

ReportedFrame = Literal["in-frame", "out-of-frame", "frameshift-truncating"]

_NORMALIZED_FRAME = {
    "in-frame": "in-frame",
    "out-of-frame": "out-of-frame",
    "frameshift-truncating": "out-of-frame",
}
_OBSERVED_FRAME_STATUSES = (None, "unknown", *_NORMALIZED_FRAME)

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


def _criterion(
    number: int,
    outcome: str,
    rationale: str,
    inputs: dict[str, Any] | None = None,
    *,
    adjusted_points: float | None = None,
    method: Literal["deterministic", "evidence", "llm"] = "deterministic",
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
        method=method,
        rationale=rationale,
        inputs=inputs or {},
    )


def evaluate_frame_match(
    observed: str | None,
    prior_frames_by_partner: dict[str, set[ReportedFrame]],
) -> FusionOncogenicityCriterion:
    """Compare the annotation's observed reading frame with reported partner frames."""
    if observed not in _OBSERVED_FRAME_STATUSES:
        raise ValueError(f"Invalid observed frame status: {observed!r}")
    frame = _NORMALIZED_FRAME.get(observed) if observed is not None else None
    for partner, frames in prior_frames_by_partner.items():
        for prior in frames:
            if prior not in _NORMALIZED_FRAME:
                raise ValueError(f"Invalid prior frame status for {partner}: {prior!r}")
    priors = {
        partner: sorted({_NORMALIZED_FRAME[prior] for prior in frames})
        for partner, frames in sorted(prior_frames_by_partner.items())
        if frames
    }
    prior_summary = "; ".join(
        f"{partner}: {', '.join(frames)}" for partner, frames in priors.items()
    ) or "none"
    if frame is None or not priors:
        outcome = "unknown"
        explanation = "A known observed frame and at least one reported partner frame are required."
    elif any(frame in frames for frames in priors.values()):
        outcome = "yes"
        explanation = "The observed frame matches a reported partner frame."
    else:
        outcome = "no"
        explanation = "The observed frame differs from all reported partner frames."

    observed_summary = observed or "unknown"
    if observed == "frameshift-truncating":
        observed_summary += " (compared as out-of-frame)"
    return _criterion(
        5,
        outcome,
        f"Observed frame: {observed_summary}. Reported partner frames: {prior_summary}. {explanation}",
        {"observed_frame_status": observed, "prior_frames_by_partner": priors},
        method="evidence",
    )


def _normalize_chromosome(chrom: str | int | None) -> str | None:
    if chrom is None:
        return None
    name = str(chrom).upper().removeprefix("CHR")
    return "MT" if name == "M" else name or None


def _score_read_through(
    annotation: Mapping[str, Any], warnings: list[str]
) -> FusionOncogenicityCriterion:
    resolved = annotation.get("resolved") or {}
    five = (resolved.get("five") or {}).get("structure") or {}
    three = (resolved.get("three") or {}).get("structure") or {}
    five_chrom = _normalize_chromosome(five.get("chrom"))
    three_chrom = _normalize_chromosome(three.get("chrom"))
    cutoff = settings.fusion_gfo_readthrough_cutoff_bp
    half_life = settings.fusion_gfo_readthrough_half_life_bp
    inputs = {
        "cutoff_bp": cutoff,
        "half_life_bp": half_life,
        "distance_bp": None,
        "chrom": five_chrom if five_chrom == three_chrom else None,
        "strand": five.get("strand") if five.get("strand") == three.get("strand") else None,
    }
    outcome = "unknown"
    rationale = "A partner transcript structure or chromosome is missing."
    adjusted_points = None

    if five_chrom and three_chrom:
        strand = inputs["strand"]
        five_tss = five.get("tss_genomic")
        three_tss = three.get("tss_genomic")
        five_end = five.get("transcript_end_genomic")
        if five_chrom != three_chrom:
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

    rationale += (
        " The panel has no formal definition of adjacent."
        f" The configured cutoff of {cutoff:,} bp is provisional and arbitrary."
        f" The exponential decay beyond the cutoff, with a half-life of {half_life:,} bp,"
        " is ACGC’s adjustment."
    )
    return _criterion(7, outcome, rationale, inputs, adjusted_points=adjusted_points)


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
    prior_frames_by_partner: dict[str, set[ReportedFrame]] | None = None,
    scenario: FusionOncogenicityScenario = "scored",
    qualitative_assessment: str | None = None,
    unscored_reason: str | None = None,
) -> FusionOncogenicityClassification:
    """Assemble scores, breaking criterion 1 ties by rubric table order.

    In qualitative and unscored scenarios, zero the display points and keep the
    would-be awarded points in inputs["informational_points"]. Store any
    differing strict score in inputs["informational_strict_points"].
    """
    if scenario == "qualitative" and not (qualitative_assessment or "").strip():
        raise ValueError("The qualitative scenario requires a qualitative assessment")
    if scenario == "unscored" and not unscored_reason:
        raise ValueError("The unscored scenario requires a reason")

    precedent_order = {outcome: index for index, outcome in enumerate(RUBRIC_POINTS[1])}
    by_number: dict[int, FusionOncogenicityCriterion] = {}
    for criterion in pre_evaluated_criteria:
        number = criterion.number
        if number in (5, 7):
            raise ValueError(f"Criterion {number} is evaluated during assembly")
        if criterion.points != RUBRIC_POINTS[number][criterion.outcome]:
            raise ValueError(f"Criterion {number} points must match the rubric")
        previous = by_number.get(number)
        if previous is not None:
            if number != 1:
                raise ValueError(f"Criterion {number} was already supplied")
            previous_rank = (previous.points, -precedent_order[previous.outcome])
            rank = (criterion.points, -precedent_order[criterion.outcome])
            if rank <= previous_rank:
                continue
        by_number[number] = criterion

    warnings = [*(annotation.get("warnings") or []), _INTERNAL_STOPS_WARNING]
    interface = annotation.get("interface") or {}
    observed = interface.get("frame_status")
    if observed in _OBSERVED_FRAME_STATUSES:
        by_number[5] = evaluate_frame_match(observed, prior_frames_by_partner or {})
    else:
        warnings.append(f"Criterion 5 treated unexpected observed frame status {observed!r} as unknown.")
        by_number[5] = evaluate_frame_match("unknown", prior_frames_by_partner or {})
        by_number[5].inputs["observed_frame_status"] = observed
    by_number[7] = _score_read_through(annotation, warnings)
    criteria = [
        by_number[number]
        if number in by_number
        else _criterion(number, "unknown", "No evaluation was supplied.")
        for number in RUBRIC_POINTS
    ]
    total = None
    if scenario == "scored":
        total = score_criteria(criteria)
    else:
        for index, criterion in enumerate(criteria):
            inputs = {**criterion.inputs, "informational_points": criterion.points}
            if criterion.strict_points is not None and criterion.strict_points != criterion.points:
                inputs["informational_strict_points"] = criterion.strict_points
            criteria[index] = criterion.model_copy(
                update={"points": 0.0, "strict_points": None, "inputs": inputs}
            )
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
