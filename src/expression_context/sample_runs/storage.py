"""Private on-disk storage for uploaded samples.

Layout under ``EXPRESSION_SAMPLES_DIR`` (never served statically; files are
only returned through the owner/admin download endpoint)::

    <root>/<run_id>/original<.tsv|.csv|.txt>[.gz]   the file as uploaded
    <root>/<run_id>/normalized.tsv.gz               hugo_symbol<TAB>tpm

Directories are created 0700 and files 0600; writes go to a temporary name
and are renamed into place. Paths stored in the table are relative to the
root and are re-checked against it on every read.
"""

from __future__ import annotations

import errno
import fcntl
import gzip
import hashlib
import os
import shutil
from pathlib import Path

from pydantic import BaseModel, Field

from src.expression_context.sample_runs.models import RUN_ID_PATTERN

NORMALIZED_NAME = "normalized.tsv.gz"


class StoragePathError(ValueError):
    pass


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SampleStorage:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).expanduser().resolve()

    def ensure_root(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def _run_dir(self, run_id: str) -> Path:
        if not RUN_ID_PATTERN.match(run_id):
            raise StoragePathError(f"invalid run id {run_id!r}")
        return self.root / run_id

    def resolve(self, relative: str) -> Path:
        path = (self.root / relative).resolve()
        if self.root not in path.parents:
            raise StoragePathError(f"path {relative!r} escapes the samples directory")
        return path

    def _write(self, path: Path, data: bytes) -> None:
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

    def save(
        self, run_id: str, original: bytes, original_suffix: str, normalized_tsv: bytes
    ) -> tuple[str, str, str]:
        """Write both files; returns (original rel path, normalized rel path,
        normalized gz sha256)."""
        self.ensure_root()
        run_dir = self._run_dir(run_id)
        run_dir.mkdir(mode=0o700, exist_ok=False)
        original_name = "original" + original_suffix
        normalized_gz = gzip.compress(normalized_tsv, compresslevel=6, mtime=0)
        try:
            self._write(run_dir / original_name, original)
            self._write(run_dir / NORMALIZED_NAME, normalized_gz)
        except BaseException:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise
        return f"{run_id}/{original_name}", f"{run_id}/{NORMALIZED_NAME}", sha256_hex(normalized_gz)

    def delete(self, run_id: str) -> None:
        """Remove a run's directory, idempotently: anything already gone —
        the directory or any entry in it, e.g. removed by a concurrent
        remover — counts as removed. Returns only once the directory is
        confirmed absent; any other failure raises ``OSError`` so the caller
        keeps the run for retry."""
        run_dir = self._run_dir(run_id)

        def onexc(function, path, exc: BaseException) -> None:
            if isinstance(exc, FileNotFoundError):
                return
            raise exc

        shutil.rmtree(run_dir, onexc=onexc)
        if os.path.lexists(run_dir):
            raise OSError(errno.ENOTEMPTY, "run directory still present after removal")

    def exists(self, run_id: str) -> bool:
        return os.path.lexists(self._run_dir(run_id))

    def preferences(self, run_id: str) -> ReportPreferences:
        path = self.resolve(f"{self._run_dir(run_id).name}/report.json")
        try:
            return ReportPreferences.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            if not path.parent.is_dir():
                raise
            return ReportPreferences()

    def save_preferences(self, run_id: str, value: ReportPreferences) -> ReportPreferences:
        directory = self._run_dir(run_id)
        # Serialize read/check/replace across workers without creating a lock file.
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if self.preferences(run_id).revision != value.revision:
                raise RevisionConflict
            updated = value.model_copy(update={"revision": value.revision + 1})
            self._write(directory / "report.json", updated.model_dump_json().encode())
            return updated
        finally:
            os.close(fd)


class RevisionConflict(Exception):
    pass


class ReportPreferences(BaseModel):
    revision: int = Field(default=0, ge=0)
    genes: list[str] = Field(default_factory=list, max_length=100)
    ranking: dict[str, float] | None = None
