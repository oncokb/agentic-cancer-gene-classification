import gzip

import pytest

from src.expression_context.sample_runs.extract_cohort import extract
from tests.test_expression_context_samples_parser import mapper, parse


@pytest.fixture
def cohort(tmp_path):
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
    return expression, clinical, out


def test_round_trip(cohort, capsys):
    expression, clinical, out = cohort
    extract(expression, clinical, ["P-0000000-T02-TG1", "P-0000002-T01-TG1"], out)
    assert "pairing needs checking" in capsys.readouterr().out
    result = parse((out / "P-0000000-T02-TG1.tsv").read_bytes(), m=mapper(2),
                   sample_id="P-0000000-T02-TG1", min_genes=1, min_mapped_genes=1)
    assert result.values == {"GENE0": 100, "GENE1": 300}
    assert (out / "P-0000000-T02-TG1.tsv").stat().st_mode & 0o777 == 0o600


def test_existing_file(cohort):
    expression, clinical, out = cohort
    extract(expression, clinical, ["P-0000000-T02-TG1"], out)
    with pytest.raises(ValueError, match="already exists"):
        extract(expression, clinical, ["P-0000000-T02-TG1"], out)


def test_unknown_id(cohort):
    expression, clinical, out = cohort
    with pytest.raises(ValueError, match="Unknown"):
        extract(expression, clinical, ["unknown"], out)


def test_missing_expression(cohort):
    expression, clinical, out = cohort
    expression.write_bytes(gzip.compress(b"SAMPLE_ID\tHUGO_SYMBOL\tTPM\n"))
    with pytest.raises(ValueError, match="no expression"):
        extract(expression, clinical, ["P-0000000-T01-IM1"], out)
    assert list(out.iterdir()) == []


def test_git_output_directory(cohort):
    expression, clinical, out = cohort
    import subprocess
    subprocess.run(["git", "init", "-q", str(out)], check=True)
    with pytest.raises(ValueError, match="outside a git"):
        extract(expression, clinical, ["unknown"], out)


def test_truncated_gzip_cleans_all_outputs(cohort):
    expression, clinical, out = cohort
    expression.write_bytes(expression.read_bytes()[:-8])
    with pytest.raises(EOFError):
        extract(expression, clinical, ["P-0000000-T01-IM1"], out)
    assert list(out.iterdir()) == []


def test_two_ids_for_same_sample(cohort):
    expression, clinical, out = cohort
    ids = ["P-0000000-T01-IM1", "P-0000000-T02-TG1"]
    extract(expression, clinical, ids, out)
    assert (out / f"{ids[0]}.tsv").read_bytes() == (out / f"{ids[1]}.tsv").read_bytes()


def test_short_clinical_rows(cohort):
    expression, clinical, out = cohort
    with clinical.open("a") as f:
        f.write("unrequested\n")
    extract(expression, clinical, ["P-0000000-T01-IM1"], out)
    with clinical.open("a") as f:
        f.write("P-0000009-T01-IM1\n")
    with pytest.raises(ValueError, match="clinical row has too few"):
        extract(expression, clinical, ["P-0000009-T01-IM1"], out)


def test_quote_does_not_merge_clinical_rows(cohort):
    expression, clinical, out = cohort
    with clinical.open("a") as f:
        f.write('irrelevant"\n')
    extract(expression, clinical, ["P-0000000-T01-IM1"], out)
    assert (out / "P-0000000-T01-IM1.tsv").exists()


@pytest.mark.parametrize("row", ["P-0000000-T01-IM1\tGENE0\n",
                                 "P-0000000-T01-IM1\tGENE0\t100\textra\n"])
def test_expression_wrong_field_count_cleans_up(cohort, row):
    expression, clinical, out = cohort
    expression.write_bytes(gzip.compress(("SAMPLE_ID\tHUGO_SYMBOL\tTPM\n" + row).encode()))
    with pytest.raises(ValueError, match="wrong number of fields"):
        extract(expression, clinical, ["P-0000000-T01-IM1"], out)
    assert list(out.iterdir()) == []


def test_quote_in_expression_does_not_merge_rows(cohort):
    expression, clinical, out = cohort
    expression.write_bytes(gzip.compress(
        b'SAMPLE_ID\tHUGO_SYMBOL\tTPM\nP-0000000-T01-IM1\tGENE0"\t100\n'
        b'P-0000000-T01-IM1\tGENE1\t200\n'))
    extract(expression, clinical, ["P-0000000-T01-IM1"], out)
    assert len((out / "P-0000000-T01-IM1.tsv").read_text().splitlines()) == 3


def test_cli_reports_zlib_error_without_traceback(monkeypatch, capsys, cohort):
    import sys
    import zlib

    from src.expression_context.sample_runs import extract_cohort

    expression, clinical, out = cohort
    monkeypatch.setattr(sys, "argv", ["extract", str(expression), str(clinical), str(out), "sample"])

    def corrupt(*args):
        raise zlib.error("corrupt gzip")

    monkeypatch.setattr(extract_cohort, "extract", corrupt)
    assert extract_cohort.main() == 1
    error = capsys.readouterr().err
    assert "corrupt gzip" in error and "Traceback" not in error
