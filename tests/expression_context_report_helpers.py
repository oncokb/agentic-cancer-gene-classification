"""Synthetic results for the sample report: one per situation it must handle."""

from __future__ import annotations

import functools
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np

from src.expression_context.adc_knowledge import lineage_panel
from src.expression_context.sample_analysis.engine import analyze_sample
from src.expression_context.sample_analysis.models import AnalysisResult, ProgramRef
from src.expression_context.sample_analysis.reference import Reference, load_bundle
from src.expression_context.sample_report.build import SampleInfo
from src.expression_context.sample_runs.cancer_types import cancer_type_names
from tests.expression_context_analysis_helpers import ne_like_bladder, sample, write_bundle

RUN_ID = "0123456789abcdef0123456789abcdef"
SAMPLE_ID = "P-0000000-T01-TG1"
INFO = SampleInfo(run_id=RUN_ID, sample_id=SAMPLE_ID, assay="Synthetic RNA assay",
                  analyzed_at=datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc))
NE_MARKERS = ("CHGA", "SYP", "ENO2", "TUBB2B", "ASCL1", "NEUROD1", "INSM1", "DLL3", "SEZ6", "NCAM1")
# The upload's limits: SAMPLE_ID_PATTERN and MAX_ASSAY_CHARS. "W" is the widest
# letter, and an assay may hold any text.
LONGEST = SampleInfo(run_id=RUN_ID, sample_id="W" * 128, assay=("W" * 59 + " <&> ") * 2,
                     analyzed_at=INFO.analyzed_at)
Case = Tuple[AnalysisResult, SampleInfo, Optional[Reference]]


@functools.cache
def bundle() -> Reference:
    with tempfile.TemporaryDirectory() as directory:
        write_bundle(Path(directory) / "v1")
        return load_bundle(Path(directory) / "v1")


def analyze(values: Dict[str, float], declared: str = "BLCA",
            reference: Optional[Reference] = None) -> AnalysisResult:
    return analyze_sample(values, declared, reference or bundle(), normalized_sha256="0" * 64)


def high_markers(group: str, cancer: str = "bladder") -> Tuple[str, ...]:
    found = next(g for g in lineage_panel(cancer) if g.name.startswith(group))
    return tuple(m.marker.symbol for m in found.markers if m.marker.direction == "high")


def wide_reference() -> Reference:
    """All 32 cohorts with crowded clusters, for the legend and the map's labels."""
    base, rng = bundle(), np.random.default_rng(5)
    codes = list(cancer_type_names())
    pick = np.arange(len(codes)) % len(base.cohorts)
    cohorts = np.asarray(codes)
    labels = np.repeat(np.arange(len(codes)), 30)
    centers = rng.uniform(-60, 60, size=(len(codes), 2))
    model = dict(base.model, cohorts=cohorts, ref_cohort_index=labels,
                 ref_tsne=centers[labels] + rng.normal(0, 4, size=(len(labels), 2)),
                 ref_pca=base.model["ref_pca"][:1].repeat(len(labels), 0)
                 + rng.normal(0, 1, size=(len(labels), base.model["ref_pca"].shape[1])),
                 ref_sample_ids=np.asarray([f"SYN-{i}" for i in range(len(labels))]))
    stats = dict(genes=base.model["universe_genes"], cohorts=cohorts, n=base._n[pick],
                 median=base._median[:, pick], mad=base._mad[:, pick],
                 quantiles=base._coarse[0][:, pick], quantile_levels=base._coarse[1])
    rows = np.asarray(sorted(base._fine_row))
    values, sample_cohorts = base._samples
    panel = dict(genes=stats["genes"][rows], gene_index=rows, cohorts=cohorts,
                 quantiles=base._fine[0][:, pick], quantile_levels=base._fine[1],
                 values=values, sample_cohort_index=sample_cohorts)
    return Reference(bundle_id="f" * 64, stats=stats, panel=panel, model=model)


def crowded() -> Case:
    """15 genes, 32 cohorts, and names longer than any real one."""
    reference = wide_reference()
    strong = {s: 4000.0 for s in (*NE_MARKERS, *high_markers("Basal"), "CEACAM5", "MET", "FOLR1",
                                  "MSLN", "CDH6", "GPC3", "CD276", "ERBB2")}
    result = analyze(sample("BLCA", **strong), reference=reference).model_copy(deep=True)
    shown = [c for c in result.candidates if c.section]
    spare = [c for c in result.candidates if not c.section and c.s is not None and c.a > 0]
    sections = ["fixed"] * 6 + ["lineage"] * 4 + ["actionable_outlier"] * 5
    shown = (shown + spare)[:15]
    for rank, (candidate, section) in enumerate(zip(shown, sections, strict=True), 1):
        candidate.rank, candidate.section = rank, section
    shown[0].symbol = "AVERYLONGGENESYMBOLTHATNOBODYUSES1"
    shown[1].adcs = [ProgramRef(name=f"Examplemab number {i} vedotin (XYZ-{i:04d})", modality="adc",
                                status=status)
                     for i, status in enumerate(["approved", "late_stage", "clinical_activity"] * 6)]
    shown[1].approval_conditions = ["HER2 IHC 3+ solid tumors", "after two earlier lines of therapy"]
    shown[2].other_modalities = [ProgramRef(name="Supercalifragilisticexpialidociousmab",
                                            modality="bispecific_t_cell_engager", status="approved")]
    result.lineage.groups[0].markers[0].symbol = "ANOTHERLONGGENESYMBOL99"
    result.candidates = shown + [c for c in result.candidates if c not in shown]
    info = SampleInfo(run_id=RUN_ID, sample_id="S" * 128, assay="W" * 128)
    return result, info, reference


@functools.cache
def inputs() -> Dict[str, Tuple[Dict[str, float], str]]:
    """The uploaded values and declared cancer type of each analyzed case."""
    values = ne_like_bladder()
    elsewhere = sample("LUAD", **{s: 900.0 for s in NE_MARKERS}, NECTIN4=0.4, TACSTD2=0.6)
    missing = {g: v for g, v in values.items()
               if g not in {"NECTIN4", "SEZ6", "CHGA", "SYP", *high_markers("Luminal")[:9]}}
    few = {g: v for i, (g, v) in enumerate(values.items()) if i % 4 == 0 or g == "NECTIN4"}
    both = sample(**{s: 260.0 for s in (*high_markers("Basal"), *high_markers("Mesench"))})
    return {
        "concordant": (values, "BLCA"),
        "discordant": (elsewhere, "BLCA"),
        "typical": (sample(), "BLCA"),
        "ambiguous": (both, "BLCA"),
        "insufficient_coverage": (few, "BLCA"),
        "missing_genes": (missing, "BLCA"),
        "no_cohort": (values, "neuroblastoma"),
        "uncovered_cancer": (sample("THCA"), "THCA"),
    }


@functools.cache
def cases() -> Dict[str, Case]:
    reference = bundle()
    results = {name: analyze(values, declared) for name, (values, declared) in inputs().items()}
    found: Dict[str, Case] = {name: (r, INFO, reference) for name, r in results.items()}
    other = results["discordant"].model_copy(deep=True)
    other.versions.bundle_id = "e" * 64
    found["mismatched_bundle"] = (other, INFO, reference)
    found["crowded"] = crowded()
    # The longest values the upload accepts, in every uploaded field the report shows.
    found["longest_fields"] = (results["discordant"], LONGEST, reference)
    return found
