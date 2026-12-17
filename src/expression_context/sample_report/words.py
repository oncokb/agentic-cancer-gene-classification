"""Wording: turns stored fields into sentences a physician can read.

Templates only. Every statement restates a field of the result; nothing is
inferred, and internal codes never appear.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from src.expression_context.adc_knowledge import Actionability
from src.expression_context.sample_analysis.models import (
    AnalysisResult,
    Candidate,
    Comparison,
    LineageGroupScore,
    ProgramRef,
)
from src.expression_context.sample_runs.cancer_types import cancer_type_names

SECTIONS = {
    "fixed": "Standard target",
    "lineage": "Lineage target",
    "actionable_outlier": "Actionable outlier",
}
SECTION_NOTES = {
    "fixed": "Standard ADC targets for the declared cancer type. Always shown, even when low or "
             "not measured.",
    "lineage": "Genes with an ADC that are markers or targets of the called lineage or, for half "
               "the credit, of the runner-up.",
    "actionable_outlier": "Genes with an ADC that are unusually high for the declared cancer type.",
}
TIERS = {
    Actionability.APPROVED_THIS_CANCER: "ADC approved for this cancer type",
    Actionability.APPROVED_OTHER: "ADC approved, but for other cancer types",
    Actionability.LATE_STAGE: "ADC in late-stage trials",
    Actionability.CLINICAL_ACTIVITY: "ADC with reported clinical activity",
    Actionability.DISCONTINUED_PRECLINICAL: "ADC discontinued or preclinical",
    Actionability.NO_ADC: "No ADC",
}
PROGRAM_STATUS = {
    "approved": "Approved",
    "late_stage": "Late-stage trials",
    "clinical_activity": "Clinical activity reported",
    "discontinued": "Discontinued",
    "unknown": "Status unknown",
}
MODALITIES = {
    "adc": "ADC", "antibody": "antibody", "bispecific_t_cell_engager": "T-cell engager",
    "cell_therapy": "cell therapy", "radioligand": "radioligand",
    "small_molecule": "small molecule", "other": "other", "unknown": "type unknown",
}
LOW = {"low_tpm": "below {midpoint} TPM", "low_for_reference": "low for the comparison cohort"}
PLACEMENT = {"concordant": "Concordant", "discordant": "Discordant",
             "indeterminate": "Indeterminate"}
ABSENT = {"missing": "Not measured in this upload",
          "not_in_reference": "Not in the reference data"}
ABSENT_SHORT = {"missing": "Not measured", "not_in_reference": "Not in reference"}


def cohort_name(code: str) -> str:
    return cancer_type_names().get(code, code)


def cohort(code: str) -> str:
    name = cohort_name(code)
    return code if name == code else f"{name} ({code})"


def listed(items: Sequence[str]) -> str:
    items = list(items)
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def declared(result: AnalysisResult) -> str:
    info = result.declared_cancer
    if info.cohorts:
        return listed([cohort(c) for c in info.cohorts])
    return info.cancer_type_name or info.declared


def agreeing(result: AnalysisResult) -> str:
    """Whom a neighbor vote agrees with: an NSCLC type counts LUAD and LUSC."""
    info = result.declared_cancer
    related = [c for c in info.concordant_cohorts if c not in info.cohorts]
    if not related:
        return declared(result)
    return f"{declared(result)} or the related {' and '.join(related)}" if info.cohorts else (
        listed([cohort(c) for c in related]))


def declared_short(result: AnalysisResult) -> str:
    return " + ".join(result.declared_cancer.cohorts) or "all cohorts"


def count(number: int, noun: str) -> str:
    return f"{number:,} {noun}" + ("" if number == 1 else "s")


def percent(fraction: Optional[float]) -> str:
    return "not available" if fraction is None else f"{100 * fraction:.0f}%"


def tpm(value: Optional[float]) -> str:
    if value is None:
        return "not measured"
    if 0 < value < 0.05:
        return "<0.1"
    return f"{value:,.0f}" if value >= 99.95 else f"{value:.1f}"


def signed(value: float) -> str:
    text = f"{abs(value):.1f}"
    return text if text == "0.0" else ("+" if value > 0 else "−") + text


def score(value: Optional[float]) -> str:
    if value is None:
        return "no score"
    text = f"{abs(value):.2f}"
    return text if text == "0.00" else ("+" if value > 0 else "−") + text


def percentile(comparison: Optional[Comparison]) -> str:
    if comparison is None:
        return "–"
    value = comparison.percentile
    if 99.95 <= value < 100:
        return ">99.9"
    if 0 < value < 0.05:
        return "<0.1"
    return f"{value:.1f}"


def low_note(candidate: Candidate, result: AnalysisResult) -> str:
    midpoint = f"{float(result.config.get('expression_midpoint_tpm', 10)):g}"
    text = " and ".join(LOW[r].format(midpoint=midpoint) for r in candidate.low_reasons)
    return text.capitalize() if text.startswith("low") else f"Low: {text}"


def programs(items: Sequence[ProgramRef], *, modality: bool = False) -> List[str]:
    """One line per status, best status first: "Approved: A, B"."""
    grouped: Dict[str, List[str]] = {}
    for item in items:
        name = f"{item.name} ({MODALITIES.get(item.modality, 'other')})" if modality else item.name
        grouped.setdefault(item.status, []).append(name)
    order = [*PROGRAM_STATUS, *sorted(set(grouped) - set(PROGRAM_STATUS))]
    return [f"{PROGRAM_STATUS.get(status, 'Status unknown')}: {', '.join(grouped[status])}"
            for status in order if status in grouped]


def top_candidate(result: AnalysisResult) -> Optional[Candidate]:
    """The shown gene with the highest stored score. Not simply rank 1: ranks run
    through the standard targets first, and those are shown even when low."""
    shown = [c for c in result.candidates if c.section is not None and c.s is not None]
    return max(shown, key=lambda c: (c.s, -(c.rank or 0)), default=None)


# ------------------------------------------------------------------- placement


def placement_detail(result: AnalysisResult) -> str:
    found, k = result.discordance, result.placement.get("k")
    if found.reason == "insufficient_coverage":
        return "Not placed: the upload covers too few reference genes."
    if found.reason == "no_tcga_cohort":
        return "The declared cancer type has no reference cohort to agree with."
    own = f"{percent(found.declared_fraction)} of the {k} nearest reference tumors are {agreeing(result)}"
    if found.top_other_cohort is None:
        return own + "."
    return f"{own}; {percent(found.top_other_fraction)} are {cohort(found.top_other_cohort)}."


def placement_sentence(result: AnalysisResult) -> str:
    found, k, name = result.discordance, result.placement.get("k"), agreeing(result)
    if found.reason == "insufficient_coverage":
        return ("Placement is indeterminate: the upload covers too few of the reference genes to "
                "look for similar tumors.")
    nearest = f"its {k} nearest reference tumors"
    if found.reason == "no_tcga_cohort":
        most = result.placement.get("cohort")
        share = found.vote_fractions.get(most)
        extra = (f" The largest group among {nearest} is {cohort(most)} ({percent(share)})."
                 if most else "")
        return (f"Placement is indeterminate: {declared(result)} has no reference cohort, so agreement with it "
                f"can't be checked.{extra}")
    own = percent(found.declared_fraction)
    if found.state == "concordant":
        return f"The sample looks like its declared cancer type: {own} of {nearest} are {name}."
    if found.state == "discordant":
        return (f"The sample resembles {cohort(found.top_other_cohort)} more than its declared cancer "
                f"type: {percent(found.top_other_fraction)} of {nearest} are "
                f"{cohort(found.top_other_cohort)} and {own} are {name}.")
    other = (f", and the largest other group is {cohort(found.top_other_cohort)} "
             f"({percent(found.top_other_fraction)})" if found.top_other_cohort else "")
    return (f"Placement is indeterminate: no cancer type has a majority. {own} of {nearest} are "
            f"{name}{other}.")


# --------------------------------------------------------------------- lineage


def _group(groups: Sequence[LineageGroupScore], name: Optional[str]) -> Optional[LineageGroupScore]:
    return next((g for g in groups if g.name == name), None)


def _support(group: Optional[LineageGroupScore]) -> str:
    if group is None:
        return ""
    return (f"{group.n_supporting} of its {group.n_measured} measured markers clearly point the "
            "expected way")


def lineage_value(result: AnalysisResult) -> str:
    call = result.lineage
    return {"called": call.call or "Called", "typical": "Typical of the cohort",
            "ambiguous": "Ambiguous", "insufficient_markers": "Not assessed"}[call.status]


def _lineage_why(result: AnalysisResult) -> str:
    call = result.lineage
    top = _group(call.groups, call.top_group)
    if call.reason == "clear_lead" and top is not None:
        return f"score {score(top.score)}; {_support(top)}"
    if call.reason == "within_cohort_range":
        return "no marker program is clearly above or below the usual range"
    if call.reason == "narrow_margin" and top is not None:
        return (f"{top.name} ({score(top.score)}) and {call.runner_up} are too close to tell apart")
    if call.reason == "low_scores_only":
        return "some marker programs are low and none is clearly high"
    if call.reason == "too_few_markers":
        return "too few markers were measured"
    return "no marker programs are defined for this cancer type"


def lineage_reference(result: AnalysisResult) -> str:
    return declared(result) if result.lineage.z_reference == "declared" else "all reference cohorts"


def lineage_detail(result: AnalysisResult) -> str:
    why = _lineage_why(result)
    return f"Compared with {lineage_reference(result)}: {why}."


def lineage_sentence(result: AnalysisResult) -> str:
    call, why = result.lineage, _lineage_why(result)
    against = f"Compared with {lineage_reference(result)}"
    if call.status == "called":
        return (f"{against}, the lineage markers that stand out are those of the {call.call} program "
                f"({why}).")
    if call.status == "typical":
        return f"{against}, the lineage markers look typical: {why}."
    if call.status == "ambiguous":
        return f"{against}, the lineage markers are ambiguous: {why}."
    return f"The lineage markers could not be assessed: {why}."


def program_value(result: AnalysisResult) -> str:
    program = result.expressed_program
    if program.status == "leading":
        return program.program or "Leading"
    return "Not assessed" if program.reason in ("too_few_markers", "no_groups") else "Unclear"


def _program_why(result: AnalysisResult) -> str:
    program = result.expressed_program
    top = _group(program.groups, program.top_group)
    if program.reason == "clear_lead" and top is not None:
        return f"score {score(top.score)}; {_support(top)}"
    if program.reason == "narrow_margin" and top is not None:
        return f"{top.name} ({score(top.score)}) and {program.runner_up} are too close to tell apart"
    if program.reason == "not_elevated":
        return "none of the cancer type's marker programs is raised"
    if program.reason == "single_group" and top is not None:
        return f"only {top.name} could be assessed ({score(top.score)}), so there is nothing to compare"
    if program.reason == "too_few_markers":
        return "too few markers were measured"
    return "no marker programs are defined for this cancer type"


def program_detail(result: AnalysisResult) -> str:
    return f"Compared with all reference cohorts: {_program_why(result)}. Descriptive only."


def program_sentence(result: AnalysisResult) -> str:
    program, why = result.expressed_program, _program_why(result)
    if program.status == "leading":
        return (f"Compared with all reference cohorts, the program the sample expresses most is "
                f"{program.program} ({why}). This is descriptive and does not affect the ranking.")
    if program.reason in ("too_few_markers", "no_groups"):
        return f"The expressed program could not be assessed: {why}."
    return f"Compared with all reference cohorts, no single program leads: {why}."


def lineage_links(candidate: Candidate, result: AnalysisResult) -> List[str]:
    """Which programs earn the gene its lineage credit, with their scores: a
    runner-up is credited even when it scores far below what a call needs."""
    roles = {result.lineage.runner_up: "Runner-up lineage", result.lineage.call: "Called lineage"}
    links = []
    for name in candidate.lineage_groups:
        group = _group(result.lineage.groups, name)
        value = score(group.score if group else None)
        links.append(f"{roles.get(name, 'Lineage')}: {name} "
                     f"({value if value == 'no score' else 'score ' + value})")
    return links


def lineage_credit(result: AnalysisResult) -> str:
    """What the score's lineage part means, for the result at hand."""
    called, runner_up = (f"{result.config[key]:g}" for key in ("lineage_called", "lineage_runner_up"))
    text = (f"{called} for a gene of the called lineage, {runner_up} for one of the runner-up only, "
            "otherwise 0")
    return text if result.lineage.call else f"{text}; no lineage was called here, so it is 0 for all"


# ----------------------------------------------------------------------- genes


def percentile_phrase(candidate: Candidate) -> str:
    gene = candidate.expression
    if gene.declared is not None:
        return (f"percentile {percentile(gene.declared)} in {' + '.join(gene.declared.cohorts)}, "
                f"{percentile(gene.all_cohorts)} across all cohorts")
    return f"percentile {percentile(gene.all_cohorts)} across all cohorts"


def gene_sentences(result: AnalysisResult) -> List[str]:
    shown = [c for c in result.candidates if c.section is not None]
    if not shown:
        return ["No gene met the conditions for display."]
    sentences = []
    top = top_candidate(result)
    if top is not None:
        sentences.append(
            f"Of the {count(len(shown), 'displayed gene')}, {top.symbol} scores highest: "
            f"{tpm(top.expression.tpm)} TPM, {percentile_phrase(top)}. {TIERS[top.tier]}.")
    low = [c.symbol for c in shown if c.section == "fixed" and c.low]
    if low:
        sentences.append(f"Low standard {'target' if len(low) == 1 else 'targets'}: {listed(low)}.")
    absent = [c.symbol for c in shown if c.expression.status != "measured"]
    if absent:
        sentences.append(f"Not measured, and not counted as zero: {listed(absent)}.")
    return sentences


def summary(result: AnalysisResult) -> List[str]:
    return [
        placement_sentence(result),
        f"{lineage_sentence(result)} {program_sentence(result)}",
        " ".join(gene_sentences(result)),
    ]


def near_threshold(result: AnalysisResult) -> List[str]:
    groups = [g for g in result.lineage.groups if g.near_threshold]
    if not groups:
        return []
    threshold = f"{float(result.config.get('lineage_min_score', 1)):g}"
    named = listed([f"{g.name} ({score(g.score)})" for g in groups])
    return [f"Close to the cutoff: {named}. A program is called from a score of {threshold}, so a "
            "small change could alter the lineage result."]


def cautions(result: AnalysisResult) -> List[str]:
    """Everything the analysis wants read with the result, once each."""
    stored = [c.message for c in (*result.lineage.cautions, *result.expressed_program.cautions)]
    return list(dict.fromkeys([*stored, *near_threshold(result), *result.warnings]))
