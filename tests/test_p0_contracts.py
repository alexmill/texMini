"""P0 contract regression tests: CI verification order, JSON error schemas, and failure kinds."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from texmini import cli, model, receipt as receipt_mod, runtime, verify as verify_mod
from texmini.model import BuildLayout, BuildOutcome, FailureKind

ROOT = Path(__file__).resolve().parents[1]
VALID_FAILURE_KINDS = {kind.value for kind in FailureKind}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run_cli_subprocess(
    args: list[str], *, cwd: Path, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, **(env or {})}
    return subprocess.run(
        [sys.executable, "-m", "texmini.cli", *args],
        cwd=cwd,
        env=merged_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


class CiVerificationOrderContractTest(unittest.TestCase):
    """P0 #1: verify committed PDFs directly without an in-place build overwriting them."""

    def _setup_project(self, root: Path, *, epoch: str = "1700000000") -> tuple[Path, bytes]:
        (root / ".git").mkdir()
        tex = root / "paper.tex"
        tex.write_text("\\documentclass{article}\n\\begin{document}Hello\\end{document}\n", encoding="utf-8")
        lock = root / "texmini.lock"
        lock.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "texmini_version": "0.8.2",
                    "snapshot_id": "tl-2026.08",
                    "repository": "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
                    "tlpdb_sha256": "a" * 64,
                    "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
                    "engine": "pdflatex",
                    "shell_escape": False,
                    "packages": [{"name": "latex", "revision": 79618}],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        pdf_bytes = f"%PDF-1.5\n%epoch={epoch}\n".encode("utf-8")
        (root / "paper.pdf").write_bytes(pdf_bytes)
        rec = receipt_mod.Receipt(
            schema_version=1,
            texmini_version="0.8.2",
            document="paper.tex",
            jobname="paper",
            latexmk_args=(),
            latexmkrc=None,
            engine="pdflatex",
            shell_escape=False,
            snapshot_id="tl-2026.08",
            tlpdb_sha256="a" * 64,
            lock_sha256=_sha256(lock.read_bytes()),
            packages=(("latex", 79618),),
            source_date_epoch=epoch,
            platform=runtime.tinytex_platform_key(),
            view_key="b" * 64,
            container=None,
            inputs=(("paper.tex", _sha256(tex.read_bytes())),),
            pdf="paper.pdf",
            pdf_sha256=_sha256(pdf_bytes),
            host_leaks=(),
        )
        receipt_mod.write_receipt(root / "paper.receipt.json", rec)
        return tex, pdf_bytes

    def _fake_rebuild_for_epoch(self, request_epoch: str, staged_tex: Path, original_lock: Path) -> BuildOutcome:
        rebuilt_pdf = f"%PDF-1.5\n%epoch={request_epoch}\n".encode("utf-8")
        pdf_path = staged_tex.with_suffix(".pdf")
        pdf_path.write_bytes(rebuilt_pdf)
        staged_tex.with_suffix(".log").write_text("Output written on paper.pdf.\n", encoding="utf-8")
        rebuilt_receipt = receipt_mod.Receipt(
            schema_version=1,
            texmini_version="0.8.2",
            document="paper.tex",
            jobname="paper",
            latexmk_args=(),
            latexmkrc=None,
            engine="pdflatex",
            shell_escape=False,
            snapshot_id="tl-2026.08",
            tlpdb_sha256="a" * 64,
            lock_sha256=_sha256(original_lock.read_bytes()),
            packages=(("latex", 79618),),
            source_date_epoch=request_epoch,
            platform=runtime.tinytex_platform_key(),
            view_key="b" * 64,
            container=None,
            inputs=(("paper.tex", _sha256(staged_tex.read_bytes())),),
            pdf="paper.pdf",
            pdf_sha256=_sha256(rebuilt_pdf),
            host_leaks=(),
        )
        return BuildOutcome(
            returncode=0,
            elapsed_seconds=0.05,
            pdf_changed=True,
            layout=BuildLayout.beside_source(str(staged_tex)),
            receipt=rebuilt_receipt,
        )

    def test_verify_after_readme_only_change_passes_and_leaves_project_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tex, original_pdf = self._setup_project(root, epoch="1700000000")
            # Simulate a later README-only commit with a completely different git timestamp.
            (root / "README.md").write_text("# Updated README\n", encoding="utf-8")

            seen_epochs: list[str | None] = []

            def fake_backend(engine, auto_install, verbose, tex_file, latexmk_args, started_at, reporter, **kwargs):
                seen_epochs.append(kwargs.get("source_date_epoch"))
                return self._fake_rebuild_for_epoch(
                    kwargs["source_date_epoch"], Path(tex_file), root / "texmini.lock"
                )

            with (
                patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1800000000"}, clear=False),
                patch("texmini.build.run_tinytex_backend", side_effect=fake_backend),
            ):
                result = verify_mod.verify_document(tex)

            self.assertEqual(result.exit_code, 0)
            self.assertEqual(result.status, "verified")
            self.assertEqual(seen_epochs, ["1700000000"])
            self.assertEqual((root / "paper.pdf").read_bytes(), original_pdf)

    def test_tampered_committed_pdf_fails_at_pdf_on_disk_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tex, _ = self._setup_project(root)
            tampered = b"%PDF-1.5\n%tampered\n"
            (root / "paper.pdf").write_bytes(tampered)

            with patch("texmini.build.run_tinytex_backend") as backend:
                result = verify_mod.verify_document(tex)

            backend.assert_not_called()
            self.assertEqual(result.exit_code, 1)
            self.assertEqual(result.status, "mismatch")
            self.assertEqual(result.checks["pdf_on_disk"].status, "fail")
            self.assertEqual((root / "paper.pdf").read_bytes(), tampered)

    def test_missing_pdf_still_verifies_and_edited_input_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tex, _ = self._setup_project(root)
            (root / "paper.pdf").unlink()

            def fake_backend(engine, auto_install, verbose, tex_file, latexmk_args, started_at, reporter, **kwargs):
                return self._fake_rebuild_for_epoch(
                    kwargs["source_date_epoch"], Path(tex_file), root / "texmini.lock"
                )

            with patch("texmini.build.run_tinytex_backend", side_effect=fake_backend):
                ok = verify_mod.verify_document(tex)
            self.assertEqual(ok.exit_code, 0)
            self.assertFalse((root / "paper.pdf").exists())

            tex.write_text("\\documentclass{article}\n\\begin{document}Edited\\end{document}\n", encoding="utf-8")
            bad = verify_mod.verify_document(tex)
            self.assertEqual(bad.exit_code, 1)
            self.assertTrue(any(m.path == "paper.tex" for m in bad.mismatches))

    def test_ci_doc_does_not_build_in_place_before_verify(self) -> None:
        doc = (ROOT / "docs" / "ci-verification.md").read_text(encoding="utf-8")
        quick_start = doc.split("## Quick start:", 1)[1].split("## Writing a receipt", 1)[0]
        verify_block = quick_start.split("```yaml", 1)[1].split("```", 1)[0]
        self.assertIn("verify --json paper.tex", verify_block)
        self.assertNotIn("--locked --reproducible", verify_block)


class JsonErrorContractTest(unittest.TestCase):
    """P0 #2 & #3: every --json command emits one JSON object on stdout and non-null failure_kind."""

    def test_bundle_json_errors_always_emit_valid_single_json_object(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            tex = project / "paper.tex"
            tex.write_text("\\documentclass{article}\\begin{document}Hi\\end{document}\n", encoding="utf-8")

            cases = [
                (["bundle", "--json", "paper.tex"], "lock_drift"),
                (["bundle", "--json", "--verbose", "paper.tex"], "lock_drift"),
                (["bundle", "--json"], "invalid_arguments"),
                (["bundle", "--json", "--unknown-flag", "paper.tex"], "invalid_arguments"),
                (["bundle", "--json", "-o"], "invalid_arguments"),
                (["bundle", "--json", "--output="], "invalid_arguments"),
                (["bundle", "--json", "--platform", "darwin", "--all-platforms", "paper.tex"], "invalid_arguments"),
            ]
            for argv, expected_kind in cases:
                with self.subTest(argv=argv):
                    proc = _run_cli_subprocess(argv, cwd=project)
                    self.assertEqual(proc.returncode, 1, proc.stderr)
                    payload = json.loads(proc.stdout)
                    self.assertEqual(payload["schema_version"], 1)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["returncode"], 1)
                    self.assertEqual(payload["failure_kind"], expected_kind)
                    self.assertIn(payload["failure_kind"], VALID_FAILURE_KINDS)
                    self.assertTrue(payload["message"])
                    self.assertIsNone(payload["output"])
                    self.assertIsNone(payload["bundle"])

            # Malformed lockfile also emits JSON with lock_drift.
            (project / "texmini.lock").write_text("{not valid json", encoding="utf-8")
            proc = _run_cli_subprocess(["bundle", "--json", "paper.tex"], cwd=project)
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["failure_kind"], "lock_drift")

    def test_verify_json_errors_always_emit_valid_single_json_object(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "paper.tex").write_text("\\documentclass{article}\\begin{document}Hi\\end{document}\n", encoding="utf-8")

            for argv in (
                ["verify", "--json"],
                ["verify", "--json", "--bogus", "paper.tex"],
                ["verify", "--json", "--bundle"],
                ["verify", "--json", "paper.tex"],
            ):
                with self.subTest(argv=argv):
                    proc = _run_cli_subprocess(argv, cwd=project)
                    self.assertEqual(proc.returncode, 2)
                    payload = json.loads(proc.stdout)
                    self.assertEqual(payload["status"], "error")
                    self.assertEqual(payload["exit_code"], 2)

            (project / "paper.receipt.json").write_text("{broken", encoding="utf-8")
            proc = _run_cli_subprocess(["verify", "--json", "paper.tex"], cwd=project)
            self.assertEqual(proc.returncode, 2)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "error")

    def test_compile_json_errors_always_populate_non_null_failure_kind(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "paper.tex").write_text("\\documentclass{article}\\begin{document}Hi\\end{document}\n", encoding="utf-8")

            subprocess_cases = [
                (["--json", "--watch", "paper.tex"], "invalid_arguments"),
                (["--json", "--engine", "invalid", "paper.tex"], "invalid_arguments"),
                (["--json", "--engine"], "invalid_arguments"),
                (["--json", "--bundle"], "invalid_arguments"),
                (["--json", "missing.tex"], "missing_project_file"),
                (["--json", "paper.tex", "missing.bib"], "missing_project_file"),
                (["--json", "--locked", "paper.tex"], "lock_drift"),
            ]
            for argv, expected_kind in subprocess_cases:
                with self.subTest(argv=argv):
                    proc = _run_cli_subprocess(argv, cwd=project)
                    self.assertEqual(proc.returncode, 1, proc.stderr)
                    payload = json.loads(proc.stdout)
                    self.assertEqual(payload["schema_version"], 1)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["failure_kind"], expected_kind)
                    self.assertIn(payload["failure_kind"], VALID_FAILURE_KINDS)
                    self.assertTrue(payload["primary_error"]["message"])

    def test_download_error_and_generic_error_map_to_non_null_failure_kinds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            tex = project / "paper.tex"
            tex.write_text("\\documentclass{article}\\begin{document}Hi\\end{document}\n", encoding="utf-8")

            cases = [
                (model.DownloadError("Error: Download failed for https://example.org/x: timed out"), "download_failed"),
                (model.OfflineError("Error: texMini is running offline"), "disabled"),
                (model.IntegrityError("Error: SHA-256 integrity check failed for x"), "integrity"),
                (model.TexMiniError("Error: Unexpected internal failure"), "runtime_error"),
            ]
            for exc, expected_kind in cases:
                with self.subTest(expected_kind=expected_kind):
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        patch("texmini.cli.run_tinytex_backend", side_effect=exc),
                        redirect_stdout(out),
                        redirect_stderr(err),
                    ):
                        code = cli.main(["--json", "--verbose", str(tex)])
                    self.assertEqual(code, 1)
                    payload = json.loads(out.getvalue())
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["failure_kind"], expected_kind)
                    self.assertIn(payload["failure_kind"], VALID_FAILURE_KINDS)

    def test_quickstart_missing_citation_vs_missing_dependency_distinction(self) -> None:
        """Executable quick-start contract: missing citation -> incomplete_pdf; missing package -> lock_drift."""
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            tex = project / "paper.tex"
            tex.write_text("\\documentclass{article}\\begin{document}\\cite{missing}\\end{document}\n", encoding="utf-8")
            (project / "paper.pdf").write_bytes(b"%PDF-1.5\n")
            (project / "paper.log").write_text(
                "LaTeX Warning: Citation `missing' on page 1 undefined on input line 1.\n"
                "LaTeX Warning: There were undefined citations.\n",
                encoding="utf-8",
            )
            cite_outcome = BuildOutcome(
                returncode=0,
                elapsed_seconds=0.1,
                pdf_changed=True,
                layout=BuildLayout.beside_source(str(tex)),
            )
            out, err = io.StringIO(), io.StringIO()
            with (
                patch("texmini.cli.run_tinytex_backend", return_value=cite_outcome),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = cli.main(["--json", str(tex)])
            self.assertEqual(code, 1)
            cite_payload = json.loads(out.getvalue())
            self.assertFalse(cite_payload["ok"])
            self.assertEqual(cite_payload["failure_kind"], "incomplete_pdf")
            self.assertIsNotNone(cite_payload["pdf_sha256"])

            drift_outcome = BuildOutcome(
                returncode=1,
                elapsed_seconds=0.1,
                pdf_changed=False,
                failure_kind=FailureKind.LOCK_DRIFT,
                missing_files=("lipsum.sty",),
                layout=BuildLayout.beside_source(str(tex)),
            )
            out, err = io.StringIO(), io.StringIO()
            with (
                patch("texmini.cli.run_tinytex_backend", return_value=drift_outcome),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = cli.main(["--json", str(tex)])
            self.assertEqual(code, 1)
            drift_payload = json.loads(out.getvalue())
            self.assertFalse(drift_payload["ok"])
            self.assertEqual(drift_payload["failure_kind"], "lock_drift")


if __name__ == "__main__":
    unittest.main()
