"""Read-only comparisons from the same input, statistics and strips as the report."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.expression_context.sample_analysis.config import AnalysisConfig
from src.expression_context.sample_analysis.engine import AnalysisFailed, _Expression
from src.expression_context.sample_analysis.runner import _read_values
from src.expression_context.sample_report import words
from src.expression_context.sample_report.build import (
    POOLED, POOLED_BOX, _Context, _distribution, _Row, _Style,
)


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gene: str = Field(default="", max_length=128)
    cohort: str = Field(default="", max_length=128)
    action: Literal["lookup", "add", "remove"] = "lookup"
    revision: int = Field(default=0, ge=0)


def expression(record, storage, context: _Context):
    if context.reference is None:
        raise AnalysisFailed("reference_unavailable", "Matching reference unavailable.")
    values = _read_values(storage.resolve(record.normalized_path), record.normalized_sha256)
    result = context.result
    config = AnalysisConfig.model_validate(result.config)
    return values, _Expression(values, context.reference, result.declared_cancer, config), config


def describe(context, values, compute, config, symbol, cohort=""):
    if symbol not in values:
        return dict(symbol=symbol, status="missing", rows=[])
    gene = compute(symbol)
    result = context.result
    target = next((c for c in result.candidates if c.symbol == symbol), None)
    rows = []
    comparisons = [(words.declared_short(result), gene.declared), ("All cohorts", gene.all_cohorts)]
    if cohort and gene.x is not None:
        comparisons.append((cohort, context.reference.compare(symbol, gene.x, [cohort], config)))
    for label, comparison in comparisons:
        if comparison is None:
            continue
        row = _distribution(context, symbol, _Row(
            _Style(label, POOLED, POOLED_BOX), comparison.cohorts, comparison, comparison.n_samples))
        rows.append(dict(label=label, n=row.n, box=row.box, dots=row.dots,
                         percentile=words.percentile(comparison), z=words.signed(comparison.z)))
    return dict(symbol=symbol, tpm=words.tpm(gene.tpm if gene.x is not None else values[symbol]),
                x=gene.x, rows=rows, adc=words.TIERS[target.tier] if target else "No ADC listed",
                status=gene.status, in_report=bool(target and target.section))
