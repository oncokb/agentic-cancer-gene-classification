"""Curator ranking overrides. Never write a changed AnalysisResult."""

from math import isfinite
from typing import TypedDict

from pydantic import BaseModel, ConfigDict, Field

from src.expression_context.sample_analysis.config import AnalysisConfig, RankWeights
from src.expression_context.sample_analysis.engine import _rank, knowledge_sha256, resolve_declared
from src.expression_context.sample_report import explore, words


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    revision: int = Field(ge=0)
    ranking: dict[str, float] | None


class Controls(TypedDict):
    defaults: dict[str, float]
    cap: float


def controls(result) -> Controls:
    config = AnalysisConfig.model_validate(result.config)
    cap = config.outlier_z_cap
    return Controls(defaults=dict(**config.weights.model_dump(), outlier_min_z=config.outlier_min_z,
                                  low_z=config.low_z), cap=cap)


def rerank(record, storage, context, settings):
    original = context.result
    defaults = controls(original)
    if settings.keys() != defaults["defaults"].keys() or not all(map(isfinite, settings.values())):
        raise ValueError
    cap = defaults["cap"]
    if not (0 <= settings["outlier_min_z"] <= cap and -cap <= settings["low_z"] < 0):
        raise ValueError
    weights = RankWeights.model_validate({k: settings[k] for k in RankWeights.model_fields})
    config = AnalysisConfig.model_validate({
        **original.config, "weights": weights, "low_z": settings["low_z"],
        "outlier_min_z": settings["outlier_min_z"]})
    if original.versions.knowledge_base_sha256 != knowledge_sha256():
        raise ValueError
    _, compute, _ = explore.expression(record, storage, context)
    if context.neighbor:
        compute.compare_with_neighbor(context.neighbor)
    _, cancer = resolve_declared(original.declared_cancer.declared, context.reference)
    candidates, sections = _rank(cancer, compute, original.lineage, config)
    return original.model_copy(update=dict(candidates=candidates, sections=sections,
                                           config=config.model_dump(mode="json")))


def comparison(original, custom):
    before = {c.symbol: c for c in original.candidates}
    return [[c.symbol, before[c.symbol].rank, c.rank, words.score(before[c.symbol].s),
             words.score(c.s), c.reason, words.low_note(c, custom) if c.low else ""]
            for c in custom.candidates if c.section or before[c.symbol].section]
