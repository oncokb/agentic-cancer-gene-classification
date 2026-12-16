import gzip

import pytest

from src.expression_context.sample_runs.extract_cohort import extract
from tests.test_expression_context_samples_parser import mapper, parse


def test_round_trip_and_failures(tmp_path, capsys):
    clinical = tmp_path / "clinical.tsv"
    clinical.write_text("SAMPLE_ID\tSAMPLE_DISPLAY_NAME\tPATIENT_ID\tCANCER_TYPE\tONCOTREE_CODE\n"
                        "P-0000000-T01-IM1\tP-0000000-T02-TG1\tP-0000000\tCancer\tCODE\n"
                        "P-0000001-T01-IM1\tP-0000002-T01-TG1\tP-0000001\t \t \n")
    expression = tmp_path / "expression.tsv.gz"
    with gzip.open(expression, "wt") as f:
        f.write("SAMPLE_ID\tHUGO_SYMBOL\tTPM\nP-0000000-T01-IM1\tGENE0\t100\n"
                "P-0000001-T01-IM1\tGENE0\t200\nP-0000000-T01-IM1\tGENE1\t300\n")
    out = tmp_path / "out"
    out.mkdir()
    extract(expression, clinical, ["P-0000000-T02-TG1", "P-0000002-T01-TG1"], out)
    assert "pairing needs checking" in capsys.readouterr().out
    result = parse((out / "P-0000000-T02-TG1.tsv").read_bytes(), m=mapper(2),
                   sample_id="P-0000000-T02-TG1", min_genes=1, min_mapped_genes=1)
    assert result.values == {"GENE0": 100, "GENE1": 300}
    assert (out / "P-0000000-T02-TG1.tsv").stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="already exists"):
        extract(expression, clinical, ["P-0000000-T02-TG1"], out)
    with pytest.raises(ValueError, match="Unknown"):
        extract(expression, clinical, ["unknown"], out)
    expression.write_bytes(gzip.compress(b"SAMPLE_ID\tHUGO_SYMBOL\tTPM\n"))
    with pytest.raises(ValueError, match="no expression"):
        extract(expression, clinical, ["P-0000000-T01-IM1"], out)
    assert not (out / "P-0000000-T01-IM1.tsv").exists()
    with pytest.raises(ValueError, match="outside a git"):
        extract(expression, clinical, ["unknown"], ".")
