"""Runs the VICC GFO fusion oncogenicity UI tests and checks their fixtures."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from src.models.schema import FusionEvidenceResult, FusionOncogenicityClassification

_FRONTEND = Path(__file__).parent / "frontend"
_TEST_SCRIPT = _FRONTEND / "test_fusion_gfo_ui.js"
_FIXTURES = _FRONTEND / "fixtures" / "gfo_classifications.json"


@pytest.mark.parametrize("name", sorted(json.loads(_FIXTURES.read_text())))
def test_gfo_ui_fixtures_match_schema(name):
    """The UI fixtures round-trip exactly through the Pydantic model, so the
    frontend is only tested against fields the API really serializes."""
    fixture = json.loads(_FIXTURES.read_text())[name]
    model = FusionOncogenicityClassification.model_validate(fixture)
    assert model.model_dump(mode="json") == fixture
    item = FusionEvidenceResult(fusion="ZNF708::RB1", oncogenicity=model)
    assert item.model_dump(mode="json")["oncogenicity"] == fixture


def test_fusion_gfo_ui_frontend():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")

    result = subprocess.run(
        [node, str(_TEST_SCRIPT)],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, (
        f"frontend GFO UI tests failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
