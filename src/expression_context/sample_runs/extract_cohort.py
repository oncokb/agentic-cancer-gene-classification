"""Extract uploadable samples from a cBioPortal long TPM cohort."""
from __future__ import annotations

import argparse
import csv
import gzip
import os
import re
import subprocess
import sys
import tempfile
import zlib
from contextlib import ExitStack
from pathlib import Path


def _open(path):
    return gzip.open(path, "rt", encoding="utf-8-sig", newline="") if str(path).endswith(".gz") else open(
        path, encoding="utf-8-sig", newline=""
    )


def extract(expression, clinical, identifiers, output):
    output = Path(output).resolve()
    if not output.is_dir():
        raise ValueError("Output directory does not exist.")
    check = subprocess.run(["git", "-C", str(output), "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True, check=False)
    if check.returncode == 0 and check.stdout.strip() == "true":
        raise ValueError("Output directory must be outside a git work tree.")
    requested = set(identifiers)
    if not requested or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", i) or i in {".", ".."}
                            for i in requested):
        raise ValueError("Sample IDs must contain only letters, numbers, dots, underscores or hyphens.")
    matches = {}
    with _open(clinical) as stream:
        reader = csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
        required = {"SAMPLE_ID", "SAMPLE_DISPLAY_NAME", "PATIENT_ID", "CANCER_TYPE", "ONCOTREE_CODE"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("Clinical file is missing required columns.")
        for row in reader:
            found = requested & {(row.get("SAMPLE_ID") or "").strip(),
                                 (row.get("SAMPLE_DISPLAY_NAME") or "").strip()}
            if found and any(row.get(column) is None for column in required):
                raise ValueError("A requested clinical row has too few fields.")
            for identifier in found:
                if identifier in matches:
                    raise ValueError("A requested ID is ambiguous in the clinical file.")
                matches[identifier] = row
    if requested - matches.keys():
        raise ValueError("Unknown sample ID requested.")
    by_sample = {}
    for identifier, row in matches.items():
        by_sample.setdefault(row["SAMPLE_ID"].strip(), []).append(identifier)
    counts = dict.fromkeys(requested, 0)
    temporary, published = [], []
    try:
        with ExitStack() as stack:
            writers = {}
            for identifier in identifiers:
                if identifier in writers:
                    continue
                destination = output / f"{identifier}.tsv"
                if destination.exists():
                    raise ValueError("An output file already exists.")
                fd, name = tempfile.mkstemp(prefix=".cohort-", dir=output, text=True)
                temporary.append(Path(name))
                handle = stack.enter_context(os.fdopen(fd, "w", encoding="utf-8", newline=""))
                writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
                writer.writerow(["SAMPLE_ID", "HUGO_SYMBOL", "TPM"])
                writers[identifier] = (writer, destination, Path(name))
            with _open(expression) as stream:
                reader = csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
                if not {"SAMPLE_ID", "HUGO_SYMBOL", "TPM"}.issubset(reader.fieldnames or []):
                    raise ValueError("Expression file is missing required columns.")
                for row in reader:
                    if None in row or any(value is None for value in row.values()):
                        raise ValueError("Expression row has the wrong number of fields.")
                    for identifier in by_sample.get((row.get("SAMPLE_ID") or "").strip(), []):
                        writers[identifier][0].writerow([row["SAMPLE_ID"], row["HUGO_SYMBOL"], row["TPM"]])
                        counts[identifier] += 1
            if not all(counts.values()):
                raise ValueError("A requested sample has no expression rows.")
        for _, destination, source in writers.values():
            os.link(source, destination)  # exclusive publication, even under races
            published.append(destination)
        for identifier, row in matches.items():
            cancer = row["CANCER_TYPE"].strip() or "blank"
            code = row["ONCOTREE_CODE"].strip() or "blank"
            print(f"{identifier}: cancer type: {cancer}; OncoTree code: {code}")
            display = row["SAMPLE_DISPLAY_NAME"].strip()
            patient = row["PATIENT_ID"].strip()
            if display and re.sub(r"-T\d+.*$", "", display) != patient:
                print(f"{identifier}: warning: RNA/DNA pairing needs checking.")
    except BaseException:
        for path in published:
            path.unlink(missing_ok=True)
        raise
    finally:
        for path in temporary:
            path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("expression")
    parser.add_argument("clinical")
    parser.add_argument("output")
    parser.add_argument("sample_ids", nargs="+")
    args = parser.parse_args()
    try:
        extract(args.expression, args.clinical, args.sample_ids, args.output)
    except (OSError, EOFError, ValueError, csv.Error, zlib.error) as exc:
        print(f"Extraction failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
