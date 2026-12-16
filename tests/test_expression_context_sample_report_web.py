"""Runs tests/frontend/test_expression_context_sample_report.js (the RNA
sample report page) under pytest, like test_expression_context_web.py."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_sample_report_frontend():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")
    result = subprocess.run(
        [node, str(ROOT / "tests" / "frontend" / "test_expression_context_sample_report.js")],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, (
        f"sample report page tests failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
