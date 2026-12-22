"""Offline consistency checks for examples/reproducible-paper (Milestone 4).

The committed ledger, generated outputs, receipt, lockfile, and PDF must agree
with each other. Regenerating them is the opt-in live test
(tests/test_reproducible_paper_live.py).
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from texmini import model, receipt, verify  # noqa: E402
from texmini.reporting import Reporter  # noqa: E402

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "reproducible-paper"


class _Quiet(Reporter):
    def status(self, message: str) -> None:
        pass


@unittest.skipUnless(EXAMPLE.is_dir(), "examples/ is not part of the source distribution")
class ReproduciblePaperExampleTests(unittest.TestCase):
    @unittest.skipIf(sys.version_info < (3, 11), "the example's ledger check uses tomllib")
    def test_ledger_matches_files_and_receipt(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "check_ledger", EXAMPLE / "analysis" / "check_ledger.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.check(EXAMPLE), [])

    @unittest.skipIf(sys.version_info < (3, 11), "the example's ledger check uses tomllib")
    def test_ledger_check_fails_without_receipt_or_with_unledgered_generated_input(self) -> None:
        import shutil
        import tempfile

        spec = importlib.util.spec_from_file_location(
            "check_ledger", EXAMPLE / "analysis" / "check_ledger.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory) / "paper"
            shutil.copytree(
                EXAMPLE, copy, ignore=shutil.ignore_patterns(".venv", "*.aux", "*.log")
            )
            receipt_path = copy / "paper.receipt.json"
            data = json.loads(receipt_path.read_text())
            data["inputs"]["generated/extra.tex"] = "0" * 64
            receipt_path.write_text(json.dumps(data))
            problems = module.check(copy)
            self.assertEqual(len(problems), 1)
            self.assertIn("generated/extra.tex", problems[0])
            receipt_path.unlink()
            problems = module.check(copy)
            self.assertEqual(len(problems), 1)
            self.assertIn("paper.receipt.json: missing", problems[0])

    def test_ci_template_pins_a_texmini_release_and_fails_on_exit_3(self) -> None:
        # The template pins the release that wrote the example's receipt (its
        # texmini_version), as docs/ci-verification.md asks; it need not be
        # the version under development, which may not be published yet.
        recorded = json.loads((EXAMPLE / "paper.receipt.json").read_text())["texmini_version"]

        workflow = (EXAMPLE / "verify-paper.yml").read_text(encoding="utf-8")
        self.assertIn(f"TEXMINI: texmini=={recorded}", workflow)
        self.assertNotRegex(workflow, r"TEXMINI: texmini\s*$")
        self.assertIn("3 inconclusive", workflow)
        self.assertIn('uvx "$TEXMINI" verify --json paper.tex', workflow)

    def test_receipt_is_canonical_relative_and_pinned(self) -> None:
        path = EXAMPLE / "paper.receipt.json"
        text = path.read_text(encoding="utf-8")
        loaded = receipt.load_receipt(path)
        self.assertEqual(receipt.serialize_receipt(loaded), text)
        self.assertEqual(loaded.source_date_epoch, "1767225600")
        self.assertEqual(loaded.engine, "pdflatex")
        self.assertEqual(
            sorted(loaded.input_map),
            [
                "generated/fig-dose-response.pdf",
                "generated/results.tex",
                "generated/table-regression.tex",
                "paper.tex",
            ],
        )
        self.assertNotRegex(text, r'"/|[A-Za-z]:\\\\|/Users/|/home/')

    def test_committed_artifacts_pass_every_static_check(self) -> None:
        stored = receipt.load_receipt(EXAMPLE / "paper.receipt.json")

        def replay(stored_receipt, cwd, document, staged_receipt, **kwargs):
            self.assertEqual(
                sorted(p.relative_to(cwd).as_posix() for p in cwd.rglob("*") if p.is_file()),
                sorted([*stored_receipt.input_map, "texmini.lock"]),
            )
            return model.BuildOutcome(0, 0.0, True, receipt=stored_receipt)

        result = verify.verify_document(
            str(EXAMPLE / "paper.tex"), reporter=_Quiet(False), run_native=replay,
            platform_key=lambda: stored.platform,
        )
        self.assertEqual(result.status, "verified", result.message)
        self.assertEqual(result.checks["pdf_on_disk"].status, "pass")

    def test_paper_reports_no_hand_typed_results(self) -> None:
        paper = (EXAMPLE / "paper.tex").read_text(encoding="utf-8")
        values = re.findall(r"\{([0-9][0-9.]*)\}$", (EXAMPLE / "generated" / "results.tex").read_text(), re.M)
        self.assertTrue(values)
        for value in values:
            self.assertNotIn(value, paper)
        self.assertIn(r"\input{generated/results.tex}", paper)

    def test_gitignore_keeps_build_byproducts_out(self) -> None:
        ignored = (EXAMPLE / ".gitignore").read_text().split()
        for pattern in ("*.aux", "*.fls", "*.fdb_latexmk", "*.log", ".venv/"):
            self.assertIn(pattern, ignored)
        self.assertNotIn("*.pdf", ignored)
        lock = json.loads((EXAMPLE / "texmini.lock").read_text())
        self.assertEqual(lock["engine"], "pdflatex")


if __name__ == "__main__":
    unittest.main()
