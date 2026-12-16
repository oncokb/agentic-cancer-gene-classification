"""Offline default-off startup & Docker packaging tests for CIViC PR 3.

Verifies that with default configuration (`civic_evidence_enabled=False`):
- The FastAPI app completes its full lifespan startup and shutdown without
  Docker, a real CIViC index, MySQL, or Redis, and `GET /health` returns 200
  with `{"status": "ok"}`.
- Neither `src.pipeline.civic` nor `src.pipeline.civic_index` is imported into
  `sys.modules` during startup, request handling, or shutdown.
- The CIViC SQLite index is never opened (directly observed via
  `sys.addaudithook` on `open` — str and bytes paths — and `sqlite3.connect`
  with decoded `file:` URIs compared by resolved full path, with a positive
  control proving all three fire and a same-named decoy in another directory
  is ignored).
- Startup, `/health`, and `/openapi.json` are identical when
  `CIVIC_INDEX_PATH` points to a valid fixture index, a missing file, or a
  corrupt file, and are unaffected by `.env` files or inherited `CIVIC_*`
  environment variables in the pytest process.
- `Settings.model_fields["civic_index_path"].default` matches the path
  installed by `Dockerfile`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts.build_civic_snapshot import build_snapshot
from src.config import Settings

pytestmark = pytest.mark.no_real_redis

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "civic"
FIXTURE_MANIFEST = FIXTURE_DIR / "manifest.pinned.json"


def _default_civic_index_path() -> str:
    """Read the declared Settings default without consulting process env vars."""
    default = Settings.model_fields["civic_index_path"].default
    assert isinstance(default, str) and default
    return default


def _clean_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a clean environment with inherited CIVIC_* and real DB/Redis vars removed."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("CIVIC_")
        and not k.upper().startswith("MYSQL_")
        and k.upper() not in {"DB_URL", "DATABASE_URL", "ACGC_ALLOW_DESTRUCTIVE_TESTS"}
    }
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["REDIS_URL"] = "redis://127.0.0.1:1/0"
    env["REDIS_SENTINEL_ENABLED"] = "false"
    env["DD_TRACE_ENABLED"] = "false"
    env["USER_STORE_BACKEND"] = "redis"
    if extra:
        env.update(extra)
    return env


# Subprocess driver executed in a fresh Python interpreter with cwd set to an
# empty temp directory so neither repo .env nor pytest-loaded modules leak in.
_LIFESPAN_PROBE_SCRIPT = r"""
import json
import os
import sqlite3
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

target_path = Path(os.environ["PROBE_TARGET_INDEX"]).resolve()
decoy_env = os.environ.get("PROBE_DECOY_INDEX")
decoy_path = Path(decoy_env).resolve() if decoy_env else None
observed_events = []


def _resolve_candidate(raw_arg, *, is_sqlite=False):
    if not isinstance(raw_arg, (str, bytes, os.PathLike)):
        return None
    text = os.fsdecode(raw_arg)
    if is_sqlite and text.startswith("file:"):
        text = unquote(urlsplit(text).path)
    if not text or (is_sqlite and text == ":memory:"):
        return None
    try:
        return Path(text).resolve()
    except OSError:
        return None


def _audit_hook(event, args):
    if event == "open":
        path_arg = args[0] if args else None
        resolved = _resolve_candidate(path_arg, is_sqlite=False)
        if resolved is not None and resolved == target_path:
            kind = "open_bytes" if isinstance(path_arg, bytes) else "open_str"
            observed_events.append({"event": "open", "kind": kind, "path": str(resolved)})
    elif event == "sqlite3.connect":
        db_arg = args[0] if args else None
        resolved = _resolve_candidate(db_arg, is_sqlite=True)
        if resolved is not None and resolved == target_path:
            observed_events.append({"event": "sqlite3.connect", "kind": "sqlite3.connect", "path": str(resolved)})


sys.addaudithook(_audit_hook)

from fastapi.testclient import TestClient  # noqa: E402
from src.config import settings  # noqa: E402
import src.main as main_module  # noqa: E402
from src.main import app  # noqa: E402

lifespan_counts = {"created": 0, "closed": 0}


class _FakeRunStore:
    async def close(self):
        lifespan_counts["closed"] += 1
        return None


async def _fake_run_store_create():
    lifespan_counts["created"] += 1
    return _FakeRunStore()


main_module.RunStore.create = staticmethod(_fake_run_store_create)

with TestClient(app) as client:
    health_resp = client.get("/health")
    openapi_resp = client.get("/openapi.json")
    modules_during_request = {
        "civic": "src.pipeline.civic" in sys.modules,
        "civic_index": "src.pipeline.civic_index" in sys.modules,
    }

modules_after_shutdown = {
    "civic": "src.pipeline.civic" in sys.modules,
    "civic_index": "src.pipeline.civic_index" in sys.modules,
}

if decoy_path is not None:
    # Opening a same-named file in a different directory must NOT trip the detector.
    with open(str(decoy_path), "rb") as fh:
        fh.read(16)
    with open(os.fsencode(decoy_path), "rb") as fh:
        fh.read(16)
    conn = sqlite3.connect(str(decoy_path))
    conn.close()

result = {
    "civic_evidence_enabled": settings.civic_evidence_enabled,
    "civic_index_path": settings.civic_index_path,
    "lifespan_counts": dict(lifespan_counts),
    "health_status": health_resp.status_code,
    "health_body": health_resp.json(),
    "openapi_status": openapi_resp.status_code,
    "openapi_body": openapi_resp.json(),
    "modules_during_request": modules_during_request,
    "modules_after_shutdown": modules_after_shutdown,
    "observed_events_before_positive_control": list(observed_events),
}

if os.environ.get("PROBE_POSITIVE_CONTROL") == "1":
    # Intentionally open the target index via str open, bytes open, and
    # CivicSnapshotIndex (which uses sqlite3.connect with a percent-encoded file: URI).
    with open(str(target_path), "rb") as fh:
        fh.read(16)
    with open(os.fsencode(target_path), "rb") as fh:
        fh.read(16)
    from src.pipeline.civic_index import CivicSnapshotIndex  # noqa: E402
    with CivicSnapshotIndex(target_path) as idx:
        idx.get_metadata()
    result["observed_events_after_positive_control"] = list(observed_events)

print(json.dumps(result, sort_keys=True))
"""


def _run_lifespan_probe(
    *,
    probe_cwd: Path,
    target_index: Path,
    civic_index_path_env: str | None = None,
    decoy_index: Path | None = None,
    positive_control: bool = False,
) -> dict[str, Any]:
    probe_cwd.mkdir(parents=True, exist_ok=True)
    extra: dict[str, str] = {"PROBE_TARGET_INDEX": str(target_index)}
    if civic_index_path_env is not None:
        extra["CIVIC_INDEX_PATH"] = civic_index_path_env
    if decoy_index is not None:
        extra["PROBE_DECOY_INDEX"] = str(decoy_index)
    if positive_control:
        extra["PROBE_POSITIVE_CONTROL"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", _LIFESPAN_PROBE_SCRIPT],
        cwd=str(probe_cwd),
        env=_clean_subprocess_env(extra),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def test_default_off_full_lifespan_health_no_imports_and_no_index_open(tmp_path: Path):
    """With default settings, full lifespan completes, /health is 200 ok, no civic modules load, and index is never opened."""
    default_rel = _default_civic_index_path()

    # 1. Pure default environment in an empty temp cwd (target is <probe_cwd>/<default_rel>).
    default_cwd = tmp_path / "default_cwd"
    default_target = (default_cwd / default_rel).resolve()
    default_res = _run_lifespan_probe(probe_cwd=default_cwd, target_index=default_target)
    assert default_res["civic_evidence_enabled"] is False
    assert default_res["civic_index_path"] == default_rel
    assert default_res["lifespan_counts"] == {"created": 1, "closed": 1}
    assert default_res["health_status"] == 200
    assert default_res["health_body"] == {"status": "ok"}
    assert default_res["openapi_status"] == 200
    assert default_res["modules_during_request"] == {"civic": False, "civic_index": False}
    assert default_res["modules_after_shutdown"] == {"civic": False, "civic_index": False}
    assert default_res["observed_events_before_positive_control"] == []

    # 2. Point CIVIC_INDEX_PATH at a real readable fixture index (with a same-named decoy
    #    in another directory) AND run the positive control proving str open, bytes open,
    #    and sqlite3.connect (via CivicSnapshotIndex) are each detected while decoy opens are not.
    fixture_dir = tmp_path / "real_target"
    fixture_dir.mkdir()
    fixture_db = fixture_dir / "civic_01-Dec-2026.sqlite"
    build_snapshot(
        pinned_manifest_path=FIXTURE_MANIFEST,
        source_dir=FIXTURE_DIR,
        output_db=fixture_db,
        output_manifest=fixture_dir / "civic_01-Dec-2026.sqlite.manifest.json",
        download=False,
    )

    decoy_dir = tmp_path / "other_dir"
    decoy_dir.mkdir()
    decoy_db = decoy_dir / fixture_db.name
    decoy_db.write_bytes(fixture_db.read_bytes())

    control_res = _run_lifespan_probe(
        probe_cwd=tmp_path / "control_cwd",
        target_index=fixture_db,
        civic_index_path_env=str(fixture_db),
        decoy_index=decoy_db,
        positive_control=True,
    )
    assert control_res["civic_evidence_enabled"] is False
    assert control_res["civic_index_path"] == str(fixture_db)
    assert control_res["lifespan_counts"] == {"created": 1, "closed": 1}
    assert control_res["health_status"] == 200
    assert control_res["health_body"] == {"status": "ok"}
    assert control_res["modules_during_request"] == {"civic": False, "civic_index": False}
    assert control_res["modules_after_shutdown"] == {"civic": False, "civic_index": False}
    # Decoy file with identical filename in another directory was opened via str, bytes, and sqlite3
    # before the positive control, and must NOT have been reported.
    assert control_res["observed_events_before_positive_control"] == []

    after_events = control_res["observed_events_after_positive_control"]
    kinds = {e["kind"] for e in after_events}
    assert "open_str" in kinds, f"Expected audit hook to detect str open(): {after_events}"
    assert "open_bytes" in kinds, f"Expected audit hook to detect bytes open(): {after_events}"
    assert "sqlite3.connect" in kinds, (
        f"Expected audit hook to detect sqlite3.connect() via CivicSnapshotIndex: {after_events}"
    )


def test_default_off_startup_health_and_openapi_identical_across_valid_missing_corrupt_index(
    tmp_path: Path,
):
    """Startup, /health, and /openapi.json are identical for valid, missing, and corrupt CIVIC_INDEX_PATH."""
    valid_db = tmp_path / "valid_civic.sqlite"
    build_snapshot(
        pinned_manifest_path=FIXTURE_MANIFEST,
        source_dir=FIXTURE_DIR,
        output_db=valid_db,
        output_manifest=tmp_path / "valid_civic.sqlite.manifest.json",
        download=False,
    )
    missing_db = tmp_path / "does_not_exist.sqlite"
    corrupt_db = tmp_path / "corrupt_civic.sqlite"
    corrupt_db.write_bytes(b"not a valid sqlite database\x00\xff\xfe" * 32)

    results = {}
    for label, db_path in (
        ("valid", valid_db),
        ("missing", missing_db),
        ("corrupt", corrupt_db),
    ):
        res = _run_lifespan_probe(
            probe_cwd=tmp_path / f"cwd_{label}",
            target_index=db_path,
            civic_index_path_env=str(db_path),
        )
        assert res["civic_evidence_enabled"] is False
        assert res["civic_index_path"] == str(db_path)
        assert res["lifespan_counts"] == {"created": 1, "closed": 1}
        assert res["health_status"] == 200
        assert res["health_body"] == {"status": "ok"}
        assert res["openapi_status"] == 200
        assert res["modules_during_request"] == {"civic": False, "civic_index": False}
        assert res["modules_after_shutdown"] == {"civic": False, "civic_index": False}
        assert res["observed_events_before_positive_control"] == []
        results[label] = res

    assert results["valid"]["health_body"] == results["missing"]["health_body"]
    assert results["valid"]["health_body"] == results["corrupt"]["health_body"]
    assert results["valid"]["openapi_body"] == results["missing"]["openapi_body"]
    assert results["valid"]["openapi_body"] == results["corrupt"]["openapi_body"]


def test_default_probe_isolated_from_dotenv_and_inherited_civic_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A .env in pytest's cwd and inherited CIVIC_* env vars must not affect the default probe."""
    dirty_cwd = tmp_path / "pytest_dirty_cwd"
    dirty_cwd.mkdir()
    (dirty_cwd / ".env").write_text(
        "CIVIC_EVIDENCE_ENABLED=true\nCIVIC_INDEX_PATH=/tmp/from-dotenv.sqlite\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(dirty_cwd)
    monkeypatch.setenv("CIVIC_INDEX_PATH", "/tmp/from-env.sqlite")
    monkeypatch.setenv("CIVIC_EVIDENCE_ENABLED", "true")

    default_rel = _default_civic_index_path()
    probe_cwd = tmp_path / "clean_probe_cwd"
    res = _run_lifespan_probe(
        probe_cwd=probe_cwd,
        target_index=(probe_cwd / default_rel).resolve(),
    )
    assert res["civic_evidence_enabled"] is False
    assert res["civic_index_path"] == default_rel
    assert res["lifespan_counts"] == {"created": 1, "closed": 1}
    assert res["health_status"] == 200
    assert res["health_body"] == {"status": "ok"}
    assert res["modules_during_request"] == {"civic": False, "civic_index": False}
    assert res["modules_after_shutdown"] == {"civic": False, "civic_index": False}
    assert res["observed_events_before_positive_control"] == []


def test_default_civic_index_path_matches_dockerfile_install_path():
    """Settings.civic_index_path default must stay aligned with the path copied into /app by Dockerfile."""
    default_rel = _default_civic_index_path()
    assert not Path(default_rel).is_absolute()
    expected_db_dest = f"/app/{default_rel}"
    expected_manifest_dest = f"{expected_db_dest}.manifest.json"

    dockerfile_text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    copy_lines = [
        line.strip()
        for line in dockerfile_text.splitlines()
        if line.strip().startswith("COPY --from=civic-snapshot")
    ]
    assert len(copy_lines) == 2, f"Expected exactly 2 CIViC COPY lines in Dockerfile: {copy_lines}"

    destinations = [line.split()[-1] for line in copy_lines]
    assert expected_db_dest in destinations, (
        f"Dockerfile must copy CIViC SQLite index to {expected_db_dest}; got {destinations}"
    )
    assert expected_manifest_dest in destinations, (
        f"Dockerfile must copy CIViC build manifest to {expected_manifest_dest}; got {destinations}"
    )

    # Confirm the pinned release version in manifest.pinned.json matches the filename in civic_index_path
    pinned = json.loads((REPO_ROOT / "data" / "civic" / "manifest.pinned.json").read_text(encoding="utf-8"))
    release = pinned["civic_release"]
    assert release in Path(default_rel).name, (
        f"Default civic_index_path {default_rel!r} does not match pinned civic_release {release!r}"
    )

    # Confirm .dockerignore excludes local raw/sqlite/manifest artifacts without excluding manifest.pinned.json
    dockerignore_lines = [
        line.strip()
        for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "data/civic/raw/" in dockerignore_lines
    assert "data/civic/*.sqlite" in dockerignore_lines
    assert "data/civic/*.manifest.json" in dockerignore_lines
    assert not any(
        re.fullmatch(r"data/civic/manifest\.pinned\.json|data/civic/\*\.json", pat)
        for pat in dockerignore_lines
    )
