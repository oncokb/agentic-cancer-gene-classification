import pytest

from src.expression_context.sample_runs.storage import RevisionConflict, SampleStorage


def test_private_preferences(tmp_path):
    storage = SampleStorage(tmp_path)
    run = "a" * 32
    storage.save(run, b"", ".tsv", b"")
    initial = storage.preferences(run)
    initial.genes.append("EGFR")
    initial.ranking = {"weight": 1}
    updated = storage.save_preferences(run, initial)
    assert updated.revision == 1
    assert updated == storage.preferences(run)
    assert (tmp_path / run / "report.json").stat().st_mode & 0o777 == 0o600
    with pytest.raises(RevisionConflict):
        storage.save_preferences(run, initial)
    storage.delete(run)
    assert not (tmp_path / run).exists()
    with pytest.raises(FileNotFoundError):
        storage.save_preferences(run, updated)
