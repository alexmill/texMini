from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from texmini import __version__, cli, model


class CliTest(unittest.TestCase):
    def test_parse_args_defaults_to_incremental_build(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = cli.parse_args(["paper.tex", "refs.bib"])

        self.assertIsNone(config.engine)
        self.assertFalse(config.clean)
        self.assertFalse(config.verbose)
        self.assertTrue(config.auto_install)
        self.assertFalse(config.watch)
        self.assertFalse(config.shell_escape)
        self.assertEqual(config.latexmk_args, ["paper.tex"])
        self.assertEqual(config.bib_files, ["refs.bib"])
        self.assertEqual(config.tex_file, "paper.tex")

    def test_parse_args_enables_clean_and_verbose(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = cli.parse_args(["--clean", "--verbose", "paper.tex"])

        self.assertTrue(config.clean)
        self.assertTrue(config.verbose)
        self.assertEqual(config.latexmk_args, ["paper.tex"])

    def test_parse_args_uses_new_clean_environment(self) -> None:
        with patch.dict(
            os.environ,
            {"TEXMINI_CLEAN": "true", "TEXMINI_AUTO_CLEAN": "false"},
            clear=True,
        ):
            config = cli.parse_args(["paper.tex"])

        self.assertTrue(config.clean)

    def test_parse_args_disables_auto_install(self) -> None:
        with patch.dict(os.environ, {"TEXMINI_AUTO_INSTALL": "false"}, clear=True):
            config = cli.parse_args(["paper.tex"])

        self.assertFalse(config.auto_install)

    def test_parse_args_selects_supported_engine(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = cli.parse_args(["--engine", "lualatex", "paper.tex"])

        self.assertEqual(config.engine, "lualatex")
        self.assertEqual(config.latexmk_args, ["paper.tex"])

    def test_parse_args_supports_watch_shell_escape_and_synctex(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = cli.parse_args(
                ["-pvc", "-shell-escape", "-synctex=1", "paper.tex"]
            )

        self.assertTrue(config.watch)
        self.assertTrue(config.shell_escape)
        self.assertEqual(
            config.latexmk_args, ["-shell-escape", "-synctex=1", "paper.tex"]
        )

    def test_parse_args_rejects_clean_watch_and_viewer_controls(self) -> None:
        with self.assertRaisesRegex(model.TexMiniError, "--clean cannot be combined"):
            cli.parse_args(["--clean", "--watch", "paper.tex"])
        with self.assertRaisesRegex(model.TexMiniError, "does not launch or control"):
            cli.parse_args(["--watch", "-view=pdf", "paper.tex"])

    def test_parse_args_accepts_view_none_in_watch_mode(self) -> None:
        config = cli.parse_args(["--watch", "-view=none", "paper.tex"])
        self.assertTrue(config.watch)
        self.assertNotIn("-view=none", config.latexmk_args)

    def test_no_clean_is_passed_to_latexmk_instead_of_recognized(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            config = cli.parse_args(["--no-clean", "paper.tex"])

        self.assertFalse(config.clean)
        self.assertEqual(config.latexmk_args, ["--no-clean", "paper.tex"])

    def test_help_describes_calm_cli_options(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            cli.print_help()

        text = output.getvalue()
        self.assertIn("--clean", text)
        self.assertIn("--lock", text)
        self.assertIn("--locked", text)
        self.assertIn("--reproducible", text)
        self.assertIn("--hermetic", text)
        self.assertIn("--watch", text)
        self.assertIn("--shell-escape", text)
        self.assertIn("--verbose", text)
        self.assertIn("--no-install", text)
        self.assertIn("hermetic", text.lower())
        self.assertNotIn("--no-clean", text)

    def test_help_and_version_do_not_import_build_runtime_or_watch(self) -> None:
        blocked = {
            "texmini.build": None,
            "texmini.lockfile": None,
            "texmini.project": None,
            "texmini.reporting": None,
            "texmini.runtime": None,
            "texmini.watch": None,
        }
        output = io.StringIO()
        with (
            patch.dict(sys.modules, blocked),
            patch.dict(os.environ, {}, clear=True),
            redirect_stdout(output),
        ):
            self.assertEqual(cli.main(["--version"]), 0)
            self.assertEqual(cli.main(["--help"]), 0)

        self.assertIn(__version__, output.getvalue())
        self.assertIn("Usage: texmini", output.getvalue())

    def _managed_root(self, directory: str) -> Path:
        root = Path(directory) / "TinyTeX"
        bin_dir = root / "bin" / "test"
        bin_dir.mkdir(parents=True)
        for name in ("latexmk", "biber", "pdflatex", "kpsewhich", "tlmgr"):
            (bin_dir / name).write_text("", encoding="utf-8")
        return root

    def test_main_retains_build_files_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("paper.tex").write_text("source", encoding="utf-8")
                Path("paper.aux").write_text("state", encoding="utf-8")
                Path("paper.pdf").write_text("pdf", encoding="utf-8")
                outcome = model.BuildOutcome(0, 0.14, True)
                output = io.StringIO()
                with (
                    patch("texmini.cli.run_tinytex_backend", return_value=outcome),
                    redirect_stdout(output),
                ):
                    result = cli.main(["paper.tex"])
                auxiliary_retained = Path("paper.aux").exists()
            finally:
                os.chdir(previous)

        self.assertEqual(result, 0)
        self.assertTrue(auxiliary_retained)
        self.assertIn("Built paper.pdf in 0.14s", output.getvalue())
        self.assertIn("retained for faster rebuilds", output.getvalue())

    def test_main_clean_removes_build_files_after_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("paper.tex").write_text("source", encoding="utf-8")
                Path("paper.aux").write_text("state", encoding="utf-8")
                Path("paper.pdf").write_text("pdf", encoding="utf-8")
                outcome = model.BuildOutcome(0, 0.2, False)
                output = io.StringIO()
                with (
                    patch("texmini.cli.run_tinytex_backend", return_value=outcome),
                    redirect_stdout(output),
                ):
                    result = cli.main(["--clean", "paper.tex"])
            finally:
                os.chdir(previous)

        self.assertEqual(result, 0)
        self.assertFalse(Path(directory, "paper.aux").exists())
        self.assertIn("paper.pdf is up to date", output.getvalue())
        self.assertIn("Removed auxiliary build files", output.getvalue())

    def test_main_marks_incomplete_document_and_retains_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                source_directory = Path("docs")
                source_directory.mkdir()
                (source_directory / "paper.tex").write_text(
                    "\\bibliography{missing}\n", encoding="utf-8"
                )
                (source_directory / "paper.pdf").write_text("pdf", encoding="utf-8")
                (source_directory / "paper.aux").write_text("state", encoding="utf-8")
                (source_directory / "paper.log").write_text(
                    "LaTeX Warning: There were undefined citations.\n", encoding="utf-8"
                )
                outcome = model.BuildOutcome(0, 0.14, True)
                output = io.StringIO()
                errors = io.StringIO()
                with (
                    patch("texmini.cli.run_tinytex_backend", return_value=outcome),
                    redirect_stdout(output),
                    redirect_stderr(errors),
                ):
                    result = cli.main(["--clean", "docs/paper.tex"])
                auxiliary_retained = (source_directory / "paper.aux").exists()
                log_retained = (source_directory / "paper.log").exists()
            finally:
                os.chdir(previous)

        self.assertEqual(result, 1)
        self.assertNotIn("Built docs/paper.pdf in 0.14s", output.getvalue())
        self.assertIn("undefined citations", errors.getvalue())
        self.assertIn("missing document content", errors.getvalue())
        self.assertIn("missing.bib", errors.getvalue())
        self.assertNotIn("Multiple bibliography files found", errors.getvalue())
        self.assertTrue(auxiliary_retained)
        self.assertTrue(log_retained)

    def test_verbose_main_still_marks_incomplete_document(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("paper.tex").write_text("source", encoding="utf-8")
                Path("paper.log").write_text(
                    "Missing character: There is no 東 in font cmr10!\n",
                    encoding="utf-8",
                )
                outcome = model.BuildOutcome(0, 0.14, True)
                errors = io.StringIO()
                with (
                    patch("texmini.cli.run_tinytex_backend", return_value=outcome),
                    redirect_stderr(errors),
                ):
                    result = cli.main(["--verbose", "paper.tex"])
            finally:
                os.chdir(previous)

        self.assertEqual(result, 1)
        self.assertIn("missing document content", errors.getvalue())

    def test_main_rejects_missing_source_before_backend_setup(self) -> None:
        output = io.StringIO()
        errors = io.StringIO()
        with (
            patch("texmini.cli.run_tinytex_backend") as backend,
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            result = cli.main(["missing.tex"])

        self.assertEqual(result, 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn(
            "LaTeX source file 'missing.tex' does not exist", errors.getvalue()
        )
        backend.assert_not_called()

    def test_main_failure_reports_line_and_partial_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("broken.tex").write_text("source", encoding="utf-8")
                Path("broken.log").write_text("log", encoding="utf-8")
                outcome = model.BuildOutcome(
                    3,
                    0.2,
                    True,
                    failure_kind="ordinary",
                    primary_error=model.PrimaryError(
                        "Undefined control sequence", "broken.tex", 4
                    ),
                )
                errors = io.StringIO()
                with (
                    patch("texmini.cli.run_tinytex_backend", return_value=outcome),
                    redirect_stderr(errors),
                ):
                    result = cli.main(["broken.tex"])
            finally:
                os.chdir(previous)

        self.assertEqual(result, 3)
        text = errors.getvalue()
        self.assertIn("Build failed: Undefined control sequence at broken.tex:4", text)
        self.assertIn("See broken.log", text)
        self.assertIn("broken.pdf may be incomplete", text)

    def test_main_no_install_explains_disabled_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("paper.tex").write_text("source", encoding="utf-8")
                outcome = model.BuildOutcome(
                    1,
                    0.1,
                    False,
                    failure_kind="disabled",
                    missing_files=("geometry.sty",),
                    primary_error=model.PrimaryError("geometry.sty is missing"),
                )
                errors = io.StringIO()
                with (
                    patch("texmini.cli.run_tinytex_backend", return_value=outcome),
                    redirect_stderr(errors),
                ):
                    result = cli.main(["--no-install", "paper.tex"])
            finally:
                os.chdir(previous)

        self.assertEqual(result, 1)
        self.assertIn("geometry.sty is missing", errors.getvalue())
        self.assertIn("disabled by --no-install", errors.getvalue())

    def test_verbose_install_subcommand_is_supported(self) -> None:
        with patch("texmini.cli.install_tinytex", return_value=0) as install:
            result = cli.main(["--verbose", "install-tinytex"])

        self.assertEqual(result, 0)
        install.assert_called_once_with(True)

    def test_json_compile_success_keeps_stdout_pure_and_emits_schema(self) -> None:
        import hashlib
        import json

        expected_keys = {
            "schema_version",
            "ok",
            "returncode",
            "engine",
            "tex_file",
            "pdf_path",
            "pdf_sha256",
            "log_path",
            "elapsed_seconds",
            "pdf_changed",
            "failure_kind",
            "primary_error",
            "warnings",
            "host_leaks",
            "lockfile",
            "receipt",
        }
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("paper.tex").write_text("\\documentclass{article}\\begin{document}Hi\\end{document}\n", encoding="utf-8")
                Path("paper.pdf").write_bytes(b"%PDF-1.5 hello\n")
                Path("paper.log").write_text("This is pdfTeX\n", encoding="utf-8")
                lock_p = Path("texmini.lock")
                receipt_p = Path("paper.receipt.json")
                lock_p.write_text("{}\n", encoding="utf-8")
                receipt_p.write_text("{}\n", encoding="utf-8")

                def fake_backend(engine, auto_install, verbose, tex_file, args, started, reporter, **kwargs):
                    reporter.status("Compiling paper.tex...")
                    reporter.stream_output("verbose transcript line\n")
                    return model.BuildOutcome(
                        0,
                        0.42,
                        True,
                        layout=model.BuildLayout.beside_source(tex_file),
                        lockfile_written=lock_p.resolve(),
                        receipt_written=receipt_p.resolve(),
                    )

                out, err = io.StringIO(), io.StringIO()
                with (
                    patch("texmini.cli.run_tinytex_backend", side_effect=fake_backend),
                    redirect_stdout(out),
                    redirect_stderr(err),
                ):
                    code = cli.main(["--json", "--verbose", "paper.tex"])
            finally:
                os.chdir(previous)

        self.assertEqual(code, 0)
        self.assertIn("Compiling paper.tex...", err.getvalue())
        self.assertIn("verbose transcript line", err.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(set(data), expected_keys)
        self.assertEqual(data["schema_version"], 1)
        self.assertTrue(data["ok"])
        self.assertEqual(data["returncode"], 0)
        self.assertEqual(data["engine"], "pdflatex")
        self.assertEqual(data["tex_file"], "paper.tex")
        self.assertEqual(data["pdf_path"], "paper.pdf")
        self.assertEqual(data["pdf_sha256"], hashlib.sha256(b"%PDF-1.5 hello\n").hexdigest())
        self.assertEqual(data["log_path"], "paper.log")
        self.assertTrue(data["pdf_changed"])
        self.assertIsNone(data["failure_kind"])
        self.assertIsNone(data["primary_error"])
        self.assertEqual(data["warnings"], [])
        self.assertEqual(data["host_leaks"], [])
        self.assertEqual(data["lockfile"], "texmini.lock")
        self.assertEqual(data["receipt"], "paper.receipt.json")

    def test_json_compile_covers_tex_failure_incomplete_pdf_lock_drift_and_hermetic_violation(self) -> None:
        import json

        cases = [
            (
                "tex_failure",
                model.BuildOutcome(
                    12,
                    0.31,
                    False,
                    failure_kind=model.FailureKind.ORDINARY,
                    primary_error=model.PrimaryError("Undefined control sequence", "paper.tex", 9),
                ),
                "This is pdfTeX\n",
                12,
                "ordinary",
                {"file": "paper.tex", "line": 9, "message": "Undefined control sequence"},
                [],
            ),
            (
                "incomplete_pdf",
                model.BuildOutcome(0, 0.25, True),
                "LaTeX Warning: There were undefined citations.\n",
                1,
                "incomplete_pdf",
                None,  # checked separately for message
                [],
            ),
            (
                "lock_drift",
                model.BuildOutcome(
                    1,
                    0.18,
                    False,
                    failure_kind=model.FailureKind.LOCK_DRIFT,
                    missing_files=("lipsum.sty",),
                    primary_error=model.PrimaryError("lipsum.sty is missing"),
                ),
                "log\n",
                1,
                "lock_drift",
                {"file": None, "line": None, "message": "lipsum.sty is missing"},
                [],
            ),
            (
                "hermetic_violation",
                model.BuildOutcome(
                    1,
                    0.22,
                    True,
                    failure_kind=model.FailureKind.HERMETIC_VIOLATION,
                    primary_error=model.PrimaryError(
                        "Hermetic locked build rejected: Loaded OS system font outside managed runtime: /System/Library/Fonts/Arial.ttf"
                    ),
                    host_leaks=("Loaded OS system font outside managed runtime: /System/Library/Fonts/Arial.ttf",),
                ),
                "log\n",
                1,
                "hermetic_violation",
                {
                    "file": None,
                    "line": None,
                    "message": "Hermetic locked build rejected: Loaded OS system font outside managed runtime: /System/Library/Fonts/Arial.ttf",
                },
                ["Loaded OS system font outside managed runtime: /System/Library/Fonts/Arial.ttf"],
            ),
        ]
        for label, outcome, log_text, expected_rc, expected_kind, expected_err, expected_leaks in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                previous = Path.cwd()
                try:
                    os.chdir(directory)
                    Path("paper.tex").write_text("\\documentclass{article}\\begin{document}x\\end{document}\n", encoding="utf-8")
                    Path("paper.pdf").write_bytes(b"%PDF-1.5\n")
                    Path("paper.log").write_text(log_text, encoding="utf-8")
                    out, err = io.StringIO(), io.StringIO()
                    with (
                        patch("texmini.cli.run_tinytex_backend", return_value=outcome),
                        redirect_stdout(out),
                        redirect_stderr(err),
                    ):
                        code = cli.main(["--json", "paper.tex"])
                finally:
                    os.chdir(previous)
                self.assertEqual(code, expected_rc)
                data = json.loads(out.getvalue())
                self.assertFalse(data["ok"])
                self.assertEqual(data["returncode"], expected_rc)
                self.assertEqual(data["failure_kind"], expected_kind)
                self.assertEqual(data["host_leaks"], expected_leaks)
                if expected_err is not None:
                    self.assertEqual(data["primary_error"], expected_err)
                else:
                    self.assertIn("missing document content", data["primary_error"]["message"])
                    self.assertEqual(data["warnings"], ["LaTeX Warning: There were undefined citations."])
                    self.assertIsNotNone(data["pdf_sha256"])

    def test_json_compile_emits_single_json_object_on_usage_or_missing_file_error(self) -> None:
        import json

        for argv in (
            ["--json", "--watch", "paper.tex"],
            ["--json", "does-not-exist.tex"],
            ["--json", "--engine", "invalid", "paper.tex"],
        ):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(argv)
                self.assertEqual(code, 1)
                data = json.loads(out.getvalue())
                self.assertEqual(data["schema_version"], 1)
                self.assertFalse(data["ok"])
                self.assertEqual(data["returncode"], 1)
                self.assertIsNotNone(data["primary_error"]["message"])


if __name__ == "__main__":
    unittest.main()
