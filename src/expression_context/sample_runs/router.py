"""HTTP API for sample uploads (mounted only when samples are enabled).

Every route requires application auth and a signed-in curator or admin
(``require_sample_curator``; refused with auth disabled). Runs are
visible to their owner and to admins (``can_read_job``); deleting and
downloading follow the same rule. Someone else's run answers 404.
"""

from __future__ import annotations

import asyncio
import os
from typing import Iterator, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response, StreamingResponse
from fastapi.routing import APIRoute
from starlette.background import BackgroundTask

from src import auth
from src.auth import CURATION_ROLES, AuthenticatedUser
from src.config import settings as acgc_settings
from src.expression_context.sample_runs import SAMPLES_STATE_ATTR
from src.expression_context.sample_runs.cancer_types import cancer_type_options
from src.expression_context.sample_runs.models import (
    RUN_ID_PATTERN,
    CancerTypeOption,
    SampleRunDetail,
    SampleRunList,
    SampleRunRecord,
)
from src.expression_context.sample_runs.multipart import (
    BodyTooLarge,
    MultipartError,
    parse_multipart,
    read_body,
)
from src.expression_context.sample_runs.parser import SampleFileError
from src.expression_context.sample_runs.service import (
    SAMPLES_PREFIX,
    InvalidUpload,
    SampleDeleteFailed,
    SampleRunService,
    detail_of,
    summary_of,
)
from src.expression_context.sample_runs.storage import StoragePathError
from src.job_store import can_read_job, job_owner
from src.request_origin import parse_origin, public_origin

# Room for the form fields and multipart framing on top of the file itself.
FORM_OVERHEAD_BYTES = 64 * 1024

NO_STORE = "no-store"
DOWNLOAD_CHUNK_BYTES = 64 * 1024


class NoStoreRoute(APIRoute):
    """Return no-store validation errors without private or non-JSON inputs."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                errors = [{key: value for key, value in error.items()
                           if key not in {"input", "ctx", "url"}} for error in exc.errors()]
                raise _refused(422, jsonable_encoder(errors)) from None

        return handle


router = APIRouter(prefix=SAMPLES_PREFIX, tags=["expression-context"], route_class=NoStoreRoute)


def _refused(status_code: int, detail, headers: Optional[dict] = None) -> HTTPException:
    """Every refusal of a sample route is no-store, like its answers: a shared
    cache must not keep a 403 or 404 about a run."""
    return HTTPException(status_code=status_code, detail=detail,
                         headers={**(headers or {}), "Cache-Control": NO_STORE})


async def require_sample_curator(request: Request) -> AuthenticatedUser:
    """A real, signed-in curator or admin.

    With application auth disabled ACGC's ``require_auth`` hands every
    request a synthetic admin; sample uploads hold patient-derived data, so
    they refuse to run then (403) instead of trusting that identity. The role
    and status are re-checked here rather than through ``can_curate``, which
    also says yes whenever auth is disabled."""
    if not acgc_settings.auth_enabled:
        raise _refused(status.HTTP_403_FORBIDDEN,
                       "Sample uploads require application sign-in (AUTH_ENABLED).")
    try:
        user = await auth.require_auth(request)
    except HTTPException as exc:  # signed out: same status, body and headers, plus no-store
        raise _refused(exc.status_code, exc.detail, exc.headers) from exc
    if user.status != "active" or user.role not in CURATION_ROLES:
        raise _refused(status.HTTP_403_FORBIDDEN, "Curator privileges required for this action.")
    return user


def get_samples_service(request: Request) -> SampleRunService:
    service = getattr(request.app.state, SAMPLES_STATE_ATTR, None)
    if service is None:
        raise _refused(status.HTTP_503_SERVICE_UNAVAILABLE, "Sample uploads are not ready.")
    return service


def require_same_origin(request: Request, user: AuthenticatedUser) -> None:
    """Same-origin evidence for cookie-authenticated writes (as
    ``require_same_origin_json`` checks, minus the JSON body requirement:
    an upload is multipart). API keys are exempt."""
    if user.auth_method == "api_key":
        return
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None:
        if fetch_site != "same-origin":
            raise _refused(403, "Cross-origin requests are forbidden.")
        return
    expected = public_origin()
    origin = request.headers.get("origin")
    if origin is None:
        referer = request.headers.get("referer") or ""
        try:
            netloc = urlsplit(referer)
            origin = f"{netloc.scheme}://{netloc.netloc}" if netloc.netloc else None
        except ValueError:
            origin = None
    actual = parse_origin(origin) if origin else None
    if expected is None or actual != expected:
        raise _refused(403, "Same-origin request evidence required.")


def _readable(record: Optional[SampleRunRecord], user: AuthenticatedUser) -> SampleRunRecord:
    if record is None or not can_read_job(record.owner, user):
        raise _refused(404, "Sample run not found.")
    return record


def _check_run_id(run_id: str) -> None:
    if not RUN_ID_PATTERN.match(run_id):
        raise _refused(404, "Sample run not found.")


def _upload_error(status_code: int, detail) -> HTTPException:
    """Upload rejections carry a validation report: never cached."""
    return _refused(status_code, detail)


def _too_large(limit: int) -> HTTPException:
    return _upload_error(413, f"The file is larger than the {limit} byte limit.")


@router.get("/cancer-types", response_model=list[CancerTypeOption])
async def list_cancer_types(
    user: AuthenticatedUser = Depends(require_sample_curator),
) -> list[CancerTypeOption]:
    """The TCGA cohort codes an upload's cancer type resolves to."""
    return cancer_type_options()


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SampleRunDetail)
async def upload_sample(
    request: Request,
    response: Response,
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> SampleRunDetail:
    """multipart/form-data: ``file`` (.tsv/.csv/.txt, optionally .gz),
    ``sample_id``, ``cancer_type``, optional ``assay``, ``notes`` and the
    column overrides ``gene_column`` / ``value_column`` (header name or
    1-based index; they win over detection and are validated)."""
    require_same_origin(request, user)
    limit = service.max_upload_bytes
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit + FORM_OVERHEAD_BYTES:
        raise _too_large(limit)
    try:
        body = await read_body(request.stream(), limit + FORM_OVERHEAD_BYTES)
        parts = parse_multipart(body, request.headers.get("content-type", ""))
    except BodyTooLarge as exc:
        raise _too_large(limit) from exc
    except MultipartError as exc:
        raise _upload_error(422, str(exc)) from exc
    upload = parts.get("file")
    if upload is None or upload.filename is None:
        raise _upload_error(422, "A 'file' upload is required.")
    if len(upload.content) > limit:
        raise _too_large(limit)

    def field(name: str) -> Optional[str]:
        part = parts.get(name)
        return part.text() if part is not None else None

    try:
        record = await service.upload(
            owner=job_owner(user),
            data=upload.content,
            filename=upload.filename,
            sample_id=field("sample_id") or "",
            cancer_type=field("cancer_type") or "",
            assay=field("assay"),
            notes=field("notes"),
            gene_column=field("gene_column"),
            value_column=field("value_column"),
        )
    except InvalidUpload as exc:
        raise _upload_error(422, str(exc)) from exc
    except SampleFileError as exc:
        raise _upload_error(
            422, {"message": str(exc), "report": exc.report.model_dump()}
        ) from exc
    response.headers["Cache-Control"] = NO_STORE
    return detail_of(record)


@router.get("", response_model=SampleRunList)
async def list_samples(
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    all: bool = Query(default=False),
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> SampleRunList:
    """The caller's runs, newest first; admins see everyone's with ``all=true``."""
    owner = None if (user.role == "admin" and all) else job_owner(user)
    records = await service.list(owner, limit=limit, offset=offset)
    response.headers["Cache-Control"] = NO_STORE
    return SampleRunList(can_view_all=user.role == "admin",
                         runs=[summary_of(r) for r in records if can_read_job(r.owner, user)])


@router.get("/{run_id}", response_model=SampleRunDetail)
async def get_sample(
    run_id: str,
    response: Response,
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> SampleRunDetail:
    _check_run_id(run_id)
    record = _readable(await service.get(run_id), user)
    response.headers["Cache-Control"] = NO_STORE
    return detail_of(record)


@router.delete("/{run_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sample(
    run_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> Response:
    """Owner or admin: removes the row and both stored files."""
    require_same_origin(request, user)
    _check_run_id(run_id)
    _readable(await service.get(run_id, include_pending=True), user)
    try:
        await service.delete(run_id)
    except SampleDeleteFailed as exc:
        raise _refused(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The sample's files could not be removed; the run is hidden and kept "
            "pending deletion, and removal will be retried. Try again later.",
            {"Retry-After": "60"},
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT,
                    headers={"Cache-Control": NO_STORE})


@router.get("/{run_id}/normalized.tsv.gz")
async def download_normalized(
    run_id: str,
    user: AuthenticatedUser = Depends(require_sample_curator),
    service: SampleRunService = Depends(get_samples_service),
) -> Response:
    """Owner or admin: the normalized ``hugo_symbol<TAB>tpm`` table, gzipped.
    The file is opened here, inside the authorized request, and that handle
    is streamed: a run deleted or pending deletion, or a file that has
    disappeared, answers 404."""
    _check_run_id(run_id)
    record = _readable(await service.get(run_id), user)  # pending deletion → 404
    not_found = _refused(404, "Sample file not found.")
    try:
        path = service.storage.resolve(record.normalized_path)
        handle = await asyncio.to_thread(open, path, "rb")
    except (StoragePathError, OSError) as exc:  # FileNotFoundError, IsADirectoryError…
        raise not_found from exc
    try:
        size = os.fstat(handle.fileno()).st_size
    except OSError as exc:
        handle.close()
        raise not_found from exc

    def chunks() -> Iterator[bytes]:
        try:
            while chunk := handle.read(DOWNLOAD_CHUNK_BYTES):
                yield chunk
        finally:
            handle.close()

    # The run id, never the sample id (patient-derived), names the file.
    filename = f"sample-run-{record.run_id}.normalized.tsv.gz"
    return StreamingResponse(
        chunks(),
        media_type="application/gzip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(size),
            "Cache-Control": NO_STORE,
            "X-Content-Type-Options": "nosniff",
        },
        background=BackgroundTask(handle.close),  # also if the client goes away early
    )
