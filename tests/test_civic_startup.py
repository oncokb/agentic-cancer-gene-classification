"""Offline default-off startup & Docker packaging tests for CIViC PR 3.

Verifies that with default configuration (`civic_evidence_enabled=False`):
- The FastAPI app completes its full lifespan startup and shutdown without
  Docker, a real CIViC index, MySQL, or Redis, and `GET /health` returns 200
  with `{"status": "ok"}`.
- Neither `src.pipeline.civic` nor `src.pipeline.civic_index` is imported into
  `sys.modules` during startup, request handling, or shutdown.
- The CIViC SQLite index is never opened (directly observed via
  `sys.addaudithook` on `open` and `sqlite3.connect`, with a positive control
  proving the detector fires when the index is intentionally opened).
- Startup, `/health`, and `/openapi.json` are identical whether
  `CIVIC_INDEX_PATH` points to a valid fixture index, a missing file, or a
  corrupt file.
- `Settings.civic_index_path` matches the path installed by `Dockerfile`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from scripts.build_civic_snapshot import build_snapshot
from src.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "civic"
FIXTURE_MANIFEST = FIXTURE_DIR / "manifest.pinned.json"


def _clean_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a clean environment with inherited CIVIC_* and real DB/Redis vars removed."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("CIVIC_")
        and not k.upper().startswith("MYSQL_")
        and k.upper() not in {"DB_URL", "DATABASE_URL", "ACGC_ALLOW_DESTRUCTIVE_TESTS"}
    }
    env["REDIS_URL"] = "redis://127.0.0.1:1/0"
    env["REDIS_SENTINEL_ENABLED"] = "false"
    env["DD_TRACE_ENABLED"] = "false"
    env["USER_STORE_BACKEND"] = "redis"
    if extra:
        env.update(extra)
    return env


# Subprocess driver executed in a fresh Python interpreter so import state
# and sys.addaudithook observations are completely isolated from pytest.
_LIFESPAN_PROBE_SCRIPT = r"""
import json
import os
import sys
from pathlib import Path

target_path = Path(os.environ["PROBE_TARGET_INDEX"]).resolve()
target_str = str(target_path)
target_name = target_path.name
observed_events = []


def _audit_hook(event, args):
    if event == "open":
        path_arg = args[0] if args else None
        if isinstance(path_arg, (str, os.PathLike)):
            raw = os.fspath(path_arg)
            try:
                resolved = str(Path(raw).resolve())
            except OSError:
                resolved = raw
            if resolved == target_str or raw == target_str or Path(raw).name == target_name:
                observed_events.append({"event": "open", "path": raw})
    elif event == "sqlite3.connect":
        db_arg = args[0] if args else None
        if isinstance(db_arg, (str, bytes, os.PathLike)):
            raw = db_arg.decode("utf-8", errors="ignore") if isinstance(db_arg, bytes) else os.fspath(db_arg)
            if target_str in raw or target_name in raw:
                observed_events.append({"event": "sqlite3.connect", "path": raw})


sys.addaudithook(_audit_hook)

from fastapi.testclient import TestClient  # noqa: E402
from src.config import settings  # noqa: E402
import src.main as main_module  # noqa: E402
from src.main import app  # noqa: E402


class _FakeRunStore:
    async def close(self):
        return None


async def _fake_run_store_create():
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

result = {
    "civic_evidence_enabled": settings.civic_evidence_enabled,
    "civic_index_path": settings.civic_index_path,
    "health_status": health_resp.status_code,
    "health_body": health_resp.json(),
    "openapi_status": openapi_resp.status_code,
    "openapi_body": openapi_resp.json(),
    "modules_during_request": modules_during_request,
    "modules_after_shutdown": modules_after_shutdown,
    "observed_events_before_positive_control": list(observed_events),
}

if os.environ.get("PROBE_POSITIVE_CONTROL") == "1":
    # Intentionally open the index via both open() and CivicSnapshotIndex (sqlite3.connect)
    # to prove the audit-hook detector fires on both event types.
    with target_path.open("rb") as fh:
        fh.read(16)
    from src.pipeline.civic_index import CivicSnapshotIndex  # noqa: E402
    with CivicSnapshotIndex(target_path) as idx:
        idx.get_metadata()
    result["observed_events_after_positive_control"] = list(observed_events)

print(json.dumps(result, sort_keys=True))
"""


def _run_lifespan_probe(
    *,
    target_index: Path,
    civic_index_path_env: str | None = None,
    positive_control: bool = False,
) -> dict[str, Any]:
    extra: dict[str, str] = {"PROBE_TARGET_INDEX": str(target_index)}
    if civic_index_path_env is not None:
        extra["CIVIC_INDEX_PATH"] = civic_index_path_env
    if positive_control:
        extra["PROBE_POSITIVE_CONTROL"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", _LIFESPAN_PROBE_SCRIPT],
        cwd=str(REPO_ROOT),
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
    fixture_db = tmp_path / "civic_01-Dec-2026.sqlite"
    build_snapshot(
        pinned_manifest_path=FIXTURE_MANIFEST,
        source_dir=FIXTURE_DIR,
        output_db=fixture_db,
        output_manifest=tmp_path / "civic_01-Dec-2026.sqlite.manifest.json",
        download=False,
    )

    # 1. Pure default environment (no CIVIC_* env vars at all)
    default_db = REPO_ROOT / Settings(_env_file=None).civic_index_path
    default_res = _run_lifespan_probe(target_index=default_db)
    assert default_res["civic_evidence_enabled"] is False
    assert default_res["health_status"] == 200
    assert default_res["health_body"] == {"status": "ok"}
    assert default_res["openapi_status"] == 200
    assert default_res["modules_during_request"] == {"civic": False, "civic_index": False}
    assert default_res["modules_after_shutdown"] == {"civic": False, "civic_index": False}
    assert default_res["observed_events_before_positive_control"] == []

    # 2. Point CIVIC_INDEX_PATH at a real readable fixture index AND run positive control
    #    proving the audit hook fires on both `open` and `sqlite3.connect` when opened on purpose.
    control_res = _run_lifespan_probe(
        target_index=fixture_db,
        civic_index_path_env=str(fixture_db),
        positive_control=True,
    )
    assert control_res["civic_evidence_enabled"] is False
    assert control_res["health_status"] == 200
    assert control_res["health_body"] == {"status": "ok"}
    assert control_res["modules_during_request"] == {"civic": False, "civic_index": False}
    assert control_res["modules_after_shutdown"] == {"civic": False, "civic_index": False}
    assert control_res["observed_events_before_positive_control"] == []

    after_events = control_res["observed_events_after_positive_control"]
    event_types = {e["event"] for e in after_events}
    assert "open" in event_types, f"Expected audit hook to detect open(): {after_events}"
    assert "sqlite3.connect" in event_types, (
        f"Expected audit hook to detect sqlite3.connect(): {after_events}"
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
        res = _run_lifespan_probe(target_index=db_path, civic_index_path_env=str(db_path))
        assert res["civic_evidence_enabled"] is False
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


def test_default_civic_index_path_matches_dockerfile_install_path():
    """Settings.civic_index_path must stay aligned with the path copied into /app by Dockerfile."""
    default_rel = Settings(_env_file=None).civic_index_path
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
