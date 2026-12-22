"""Check pubdata.toml against the files on disk and against the build receipt.

Exits 1 and names every file whose content no longer matches its recorded
SHA-256: the data, the analysis script, uv.lock, or a tracked output. Outputs
that LaTeX reads must also appear in paper.receipt.json with the same digest,
and every file under generated/ that the paper reads must be a ledger output.
This links the data, the ledger, the receipt, and the PDF. A missing receipt
is a failure.

Standard library only (Python 3.11+). Run from this directory:

  uv run --frozen python analysis/check_ledger.py
"""

from __future__ import annotations

import hashlib
import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def sha256(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def check(root: Path = ROOT, receipt_name: str = "paper.receipt.json") -> list[str]:
    ledger = tomllib.loads((root / "pubdata.toml").read_text(encoding="utf-8"))
    generator = ledger["generator"]
    recorded = [
        (generator["script"], generator["sha256"]),
        ("uv.lock", generator["uv_lock_sha256"]),
        *((item["path"], item["sha256"]) for item in ledger["inputs"]),
        *((item["path"], item["sha256"]) for item in ledger["outputs"]),
    ]
    problems = []
    for path, expected in recorded:
        actual = sha256(root / path)
        if actual != expected:
            problems.append(f"{path}: ledger {expected}, on disk {actual or 'missing'}")

    receipt_path = root / receipt_name
    if not receipt_path.is_file():
        problems.append(
            f"{receipt_name}: missing; build it with "
            "`texmini --locked --reproducible --receipt paper.tex`"
        )
        return problems
    receipt_inputs = json.loads(receipt_path.read_text(encoding="utf-8"))["inputs"]
    ledger_outputs = {item["path"]: item["sha256"] for item in ledger["outputs"]}
    for path, digest in ledger_outputs.items():
        if path.endswith((".tex", ".pdf")) and path not in receipt_inputs:
            problems.append(f"{path}: in the ledger but not read by the paper ({receipt_name})")
        elif path in receipt_inputs and receipt_inputs[path] != digest:
            problems.append(f"{path}: ledger {digest}, {receipt_name} {receipt_inputs[path]}")
    # Every generated file the paper reads must come from the analysis: a
    # hand-written file under generated/ would bypass the ledger.
    for path in sorted(receipt_inputs):
        if path.startswith("generated/") and path not in ledger_outputs:
            problems.append(
                f"{path}: read by the paper ({receipt_name}) but not an output in pubdata.toml"
            )
    return problems


def main() -> int:
    problems = check()
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print("Ledger check failed: rerun analysis/run.py, then rebuild the receipt.", file=sys.stderr)
        return 1
    print("Ledger matches the files on disk and the receipt.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
