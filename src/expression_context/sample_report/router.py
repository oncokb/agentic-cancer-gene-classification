"""The report page and its SVG, PDF and PNG downloads.

Same rules as the other sample routes: a signed-in curator or admin, someone
else's (or a deleted) run answers 404, no-store. A signed-out browser is sent
through /login. Nothing here names the sample outside the document itself: files,
URLs and logs carry the run id.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Dict, Literal, Union

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import ValidationError

from src.auth import AuthenticatedUser
from src.expression_context.sample_analysis.engine import AnalysisFailed
from src.expression_context.sample_report import explore, preview
from src.expression_context.sample_report.build import _Context
from src.expression_context.sample_runs.storage import RevisionConflict
from src.expression_context.sample_analysis.models import AnalysisResult
from src.expression_context.sample_analysis.router import get_runner
from src.expression_context.sample_analysis.runner import SampleAnalysisRunner
from src.expression_context.sample_report import page
from src.expression_context.sample_report.build import Report, SampleInfo, render_svg
from src.expression_context.sample_report.convert import (
    ConversionFailed,
    Limiter,
    ReportBusy,
    convert,
)
from src.expression_context.sample_report.page import Reason
from src.expression_context.sample_report.svg import stylesheet_csp_hash
from src.expression_context.sample_runs.models import SampleRunRecord
from src.expression_context.sample_runs.router import (
    NO_STORE,
    NoStoreRoute,
    _check_run_id,
    _refused,
    _readable,
    get_samples_service,
    require_sample_curator,
    require_same_origin,
)
from src.expression_context.sample_runs.service import SAMPLES_PREFIX, SampleRunService
from src.expression_context.web import NO_CACHE, _login_redirect

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).with_name("static")
ASSETS: Dict[str, str] = {
    "sample-report.js": "text/javascript; charset=utf-8",
    "sample-report.css": "text/css; charset=utf-8",
}
MEDIA_TYPES = {"svg": "image/svg+xml", "pdf": "application/pdf", "png": "image/png"}
BUSY = Reason("busy", "Too many reports are being made. Try again in a minute.")
UNSUPPORTED = Reason("unsupported_result",
                     "It was made by another version of the analysis and can't be shown.")
LIMITER_ATTR = "expression_context_report_limiter"

router = APIRouter(prefix=SAMPLES_PREFIX, tags=["expression-context"], route_class=NoStoreRoute)
page_router = APIRouter(prefix=page.PAGE_PREFIX, include_in_schema=False)


def get_limiter(request: Request) -> Limiter:
    """One per app: drawing and converting share it."""
    state = request.app.state
    if not hasattr(state, LIMITER_ATTR):
        setattr(state, LIMITER_ATTR, Limiter())
    return getattr(state, LIMITER_ATTR)


async def _authorized(run_id: str, user: AuthenticatedUser,
                      service: SampleRunService) -> SampleRunRecord:
    _check_run_id(run_id)
    return _readable(await service.get(run_id), user)


async def _draw(record: SampleRunRecord, runner: SampleAnalysisRunner,
                ) -> Union[Report, Reason]:
    """The report of the stored result, or why there is none. Needs a limiter slot."""
    found = await runner.read(record.run_id)
    if found is None:  # deleted since the caller was authorized
        raise _refused(404, "Sample run not found.")
    _, stored, reason = found
    if stored is None:
        return Reason(*reason)
    try:
        result = AnalysisResult.model_validate(stored)
    except ValidationError:  # its message quotes the result: don't log it
        logger.warning("The stored analysis of sample run %s has another format", record.run_id)
        return UNSUPPORTED
    info = SampleInfo(run_id=record.run_id, sample_id=record.sample_id, assay=record.assay,
                      analyzed_at=record.updated_at)
    return await asyncio.to_thread(render_svg, result, info, await runner.reference.get())


@page_router.get("/static/{asset}")
async def report_asset(asset: str) -> Response:
    if asset not in ASSETS:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(STATIC_DIR / asset, media_type=ASSETS[asset], headers=NO_CACHE)


@page_router.get("/{run_id}/report")
async def report_page(
    run_id: str,
    request: Request,
    service: SampleRunService = Depends(get_samples_service),
    runner: SampleAnalysisRunner = Depends(get_runner),
    limiter: Limiter = Depends(get_limiter),
) -> Response:
    try:
        redirect = await _login_redirect(request)
    except HTTPException as exc:  # sessions unavailable
        raise _refused(exc.status_code, exc.detail, exc.headers) from exc
    if redirect:
        redirect.headers["Cache-Control"] = NO_STORE
        return redirect
    user = await require_sample_curator(request)
    record = await _authorized(run_id, user, service)
    status = 200
    try:
        async with limiter.slot():
            # Read again: a re-run may have ended while this request was in line.
            record = await _authorized(run_id, user, service)
            drawn = await _draw(record, runner)
    except ReportBusy:
        drawn, status = BUSY, 503
    await _authorized(run_id, user, service)  # deleted meanwhile -> 404
    no_reference = runner.reference.unavailable_reason is not None
    if isinstance(drawn, Reason):
        html = page.reason_page(run_id, drawn,
                                can_rerun=page.rerun_allowed(drawn, no_reference))
    else:
        html = page.report_page(run_id, drawn.svg.decode("utf-8"), complete=drawn.has_reference,
                                can_rerun=page.rerun_allowed(None, no_reference))
    return HTMLResponse(html, status_code=status, headers=page.headers())


def _refuse(status_code: int, reason: Reason, **headers: str) -> HTTPException:
    return _refused(status_code, {"code": reason.code, "message": reason.message}, headers)


def _personalized(record, storage, context, include_genes, custom):
    prefs = storage.preferences(record.run_id)
    if custom:
        if not prefs.ranking:
            raise _refused(409, "No custom ranking saved.")
        context.result = preview.rerank(record, storage, context, prefs.ranking)
    extras = []
    if include_genes:
        inputs = explore.expression(record, storage, context)
        extras = [explore.describe(context, *inputs, symbol) for symbol in prefs.genes]
    return render_svg(context.result, context.sample, context.reference, extras=extras, custom=custom)


async def _document(record, kind, runner, service, include_genes, custom) -> bytes:
    if include_genes or custom:
        context = await _context(record, runner)
        try:
            drawn = await asyncio.to_thread(_personalized, record, service.storage, context,
                                            include_genes, custom)
        except (AnalysisFailed, FileNotFoundError, ValueError):
            raise _refused(409, "Sample input unavailable.") from None
    else:
        drawn = await _draw(record, runner)
    if isinstance(drawn, Reason):
        raise _refuse(409, drawn)
    return drawn.svg if kind == "svg" else await convert(drawn.svg, kind, drawn.height)


@router.get("/{run_id}/report.{kind}", response_class=Response, responses={
    200: {"content": {media: {} for media in MEDIA_TYPES.values()}},
    409: {"description": "The run has no result to draw (yet)."},
    503: {"description": "Too many reports at once, or the conversion failed."},
})
async def download_report(
    run_id: str,
    kind: Literal["svg", "pdf", "png"],
    include_genes: bool = False,
    custom: bool = False,
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
    runner: SampleAnalysisRunner = Depends(get_runner),
    limiter: Limiter = Depends(get_limiter),
) -> Response:
    """The report page's document as a file. SVG is the source; PDF and PNG are
    converted from it."""
    await _authorized(run_id, user, service)
    try:
        async with limiter.slot():
            content = await _document(await _authorized(run_id, user, service), kind, runner,
                                      service, include_genes and kind == "pdf", custom)
    except ReportBusy as exc:
        raise _refuse(503, BUSY, **{"Retry-After": "30"}) from exc
    except ConversionFailed as exc:
        logger.error("Could not convert the report of sample run %s to %s", run_id, kind)
        raise _refuse(503, Reason("conversion_failed", str(exc))) from exc
    await _authorized(run_id, user, service)  # deleted meanwhile -> 404
    return Response(content, media_type=MEDIA_TYPES[kind], headers=_file_headers(run_id, kind, custom))


def _file_headers(run_id: str, kind: str, custom: bool = False) -> Dict[str, str]:
    suffix = "-custom" if custom else ""
    return {
        "Content-Disposition": f'attachment; filename="rna-report-{run_id}{suffix}.{kind}"',
        "Cache-Control": NO_STORE,
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": (f"default-src 'none'; style-src {stylesheet_csp_hash()}; "
                                    "font-src data:; sandbox"),
    }


async def _context(record, runner):
    found = await runner.read(record.run_id)
    if not found or not found[1]:
        raise _refused(409, "Analysis unavailable.")
    try:
        result = AnalysisResult.model_validate(found[1])
    except ValidationError:
        raise _refuse(409, UNSUPPORTED) from None
    info = SampleInfo(record.run_id, record.sample_id, record.updated_at, record.assay)
    context = _Context(result, info, await runner.reference.get())
    if not context.reference:
        raise _refused(409, "Matching reference unavailable.")
    return context


@router.post("/{run_id}/genes")
async def genes(
    run_id: str, lookup: explore.Lookup, request: Request, response: Response,
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
    runner: SampleAnalysisRunner = Depends(get_runner),
    limiter: Limiter = Depends(get_limiter),
):
    require_same_origin(request, user)
    record = await _authorized(run_id, user, service)
    response.headers["Cache-Control"] = NO_STORE
    try:
        async with limiter.slot():
            context = await _context(record, runner)
            prefs = await asyncio.to_thread(service.storage.preferences, run_id)
            if context.reference is None:
                raise _refused(409, "Matching reference unavailable.")
            cohorts = context.reference.cohorts
            detail = None
            if lookup.gene.strip():
                if lookup.cohort and lookup.cohort not in cohorts:
                    raise _refused(422, "Unknown cohort.")
                values, compute, config = await asyncio.to_thread(
                    explore.expression, record, service.storage, context)
                key = lookup.gene.strip().upper()
                symbol = next((s for s in values if s.upper() == key), None)
                if not symbol:
                    symbol = (await service.gene_mapper()).map(key, "symbol")
                if symbol not in values:
                    raise _refused(404, "Gene not measured in this run.")
                detail = await asyncio.to_thread(explore.describe, context, values, compute,
                                                 config, symbol, lookup.cohort)
                if lookup.action != "lookup":
                    if lookup.revision != prefs.revision:
                        raise RevisionConflict
                    if lookup.action == "add" and symbol not in prefs.genes:
                        if len(prefs.genes) >= 100:
                            raise _refused(422, "My genes already contains 100 genes.")
                        prefs.genes.append(symbol)
                    if lookup.action == "remove" and symbol in prefs.genes:
                        prefs.genes.remove(symbol)
                    prefs = await asyncio.to_thread(service.storage.save_preferences, run_id, prefs)
                detail = {**detail, "added": symbol in prefs.genes and not detail["in_report"]}
    except RevisionConflict:
        raise _refused(409, "Preferences changed. Reload this page.") from None
    except FileNotFoundError:
        raise _refused(404, "Sample run not found.") from None
    except AnalysisFailed:
        raise _refused(409, "Sample input unavailable.") from None
    except ReportBusy:
        raise _refuse(503, BUSY) from None
    await _authorized(run_id, user, service)
    return dict(cohorts=cohorts, preferences=prefs, gene=detail,
                controls=preview.controls(context.result))


@router.post("/{run_id}/ranking")
async def ranking(
    run_id: str, change: preview.Change, request: Request, response: Response,
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
    runner: SampleAnalysisRunner = Depends(get_runner),
    limiter: Limiter = Depends(get_limiter),
):
    require_same_origin(request, user)
    record = await _authorized(run_id, user, service)
    response.headers["Cache-Control"] = NO_STORE
    try:
        async with limiter.slot():
            context = await _context(record, runner)
            prefs = await asyncio.to_thread(service.storage.preferences, run_id)
            if prefs.revision != change.revision:
                raise RevisionConflict
            rows = []
            if change.ranking is not None:
                custom = await asyncio.to_thread(preview.rerank, record, service.storage, context,
                                                 change.ranking)
                rows = preview.comparison(context.result, custom)
            if prefs.ranking != change.ranking:
                prefs.ranking = change.ranking
                prefs = await asyncio.to_thread(service.storage.save_preferences, run_id, prefs)
    except RevisionConflict:
        raise _refused(409, "Preferences changed. Reload this page.") from None
    except (ValueError, AnalysisFailed):
        raise _refused(422, "Check weights and thresholds, or re-run if the reference changed.") from None
    except FileNotFoundError:
        raise _refused(404, "Sample run not found.") from None
    except ReportBusy:
        raise _refuse(503, BUSY) from None
    await _authorized(run_id, user, service)
    return dict(preferences=prefs, comparison=rows)
