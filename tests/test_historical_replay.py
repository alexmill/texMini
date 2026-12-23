"""Historical schema replay & compatibility contract tests (offline)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from texmini import lockfile, model, receipt as receipt_mod, runtime, verify as verify_mod
from texmini.model import BuildLayout, BuildOutcome


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class HistoricalReplayCompatibilityTest(unittest.TestCase):
    """Verify frozen v1 lockfiles and receipts from earlier releases remain readable without edits."""

    def test_frozen_0_7_1_native_and_container_lockfiles_parse_unchanged(self) -> None:
        native_lock_v071 = {
            "schema_version": 1,
            "texmini_version": "0.7.1",
            "snapshot_id": "tl-2026.08",
            "repository": "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
            "tlpdb_sha256": "fb1e2d54db008dfdfe892a04432cc53e5521815e47580e2023e3a6e2ee83009c",
            "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
            "engine": "pdflatex",
            "shell_escape": False,
            "packages": [
                {"name": "graphics", "revision": 79234},
                {"name": "latex", "revision": 79618},
            ],
        }
        parsed_native = lockfile.parse_lockfile(native_lock_v071)
        self.assertEqual(parsed_native.snapshot_id, "tl-2026.08")
        self.assertIsNone(parsed_native.container_image)
        self.assertEqual(len(parsed_native.packages), 2)

        container_lock_v080 = {
            **native_lock_v071,
            "texmini_version": "0.8.0",
            "container_image": f"ghcr.io/alexmill/texmini@sha256:{'c' * 64}",
            "container_platform": "linux/amd64",
        }
        parsed_container = lockfile.parse_lockfile(container_lock_v080)
        self.assertEqual(
            parsed_container.container_image,
            f"ghcr.io/alexmill/texmini@sha256:{'c' * 64}",
        )
        self.assertEqual(parsed_container.container_platform, "linux/amd64")

    def test_unsupported_schema_versions_fail_cleanly(self) -> None:
        bad_lock = {
            "schema_version": 99,
            "texmini_version": "9.0.0",
            "snapshot_id": "tl-2099.01",
            "repository": "https://example.org/tlnet",
            "tlpdb_sha256": None,
            "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
            "engine": "pdflatex",
            "shell_escape": False,
            "packages": [],
        }
        with self.assertRaises(model.TexMiniError):
            lockfile.parse_lockfile(bad_lock)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "texmini.lock").write_text(json.dumps(bad_lock), encoding="utf-8")
            with self.assertRaises(model.TexMiniError) as ctx:
                lockfile.load_lockfile(root / "texmini.lock")
            self.assertEqual(ctx.exception.kind, model.FailureKind.LOCK_DRIFT)

            bad_receipt = root / "paper.receipt.json"
            bad_receipt.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
            result = verify_mod.verify_document(root / "paper.tex")
            self.assertEqual(result.exit_code, 2)
            self.assertEqual(result.status, "error")

        with self.assertRaises(model.TexMiniError):
            runtime._parse_runtime_manifest({"schema_version": 99})

    def test_verify_reports_pdf_equality_separately_when_view_key_differs(self) -> None:
        """If PDF bytes match identically but view_key differs, report pdf_sha256=pass while staying strict."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            tex = root / "paper.tex"
            tex.write_text("\\documentclass{article}\\begin{document}Hi\\end{document}\n", encoding="utf-8")
            lock = root / "texmini.lock"
            lock.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "texmini_version": "0.8.0",
                        "snapshot_id": "tl-2026.08",
                        "repository": "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
                        "tlpdb_sha256": "a" * 64,
                        "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
                        "engine": "pdflatex",
                        "shell_escape": False,
                        "packages": [{"name": "latex", "revision": 79618}],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            pdf_bytes = b"%PDF-1.5\n%identical-bytes\n"
            (root / "paper.pdf").write_bytes(pdf_bytes)
            platform_key = runtime.tinytex_platform_key()
            rec = receipt_mod.Receipt(
                schema_version=1,
                texmini_version="0.8.0",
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
                source_date_epoch="1767225600",
                platform=platform_key,
                view_key="1" * 64,
                container=None,
                inputs=(("paper.tex", _sha256(tex.read_bytes())),),
                pdf="paper.pdf",
                pdf_sha256=_sha256(pdf_bytes),
                host_leaks=(),
            )
            receipt_mod.write_receipt(root / "paper.receipt.json", rec)

            def fake_backend(engine, auto_install, verbose, tex_file, latexmk_args, started_at, reporter, **kwargs):
                staged_tex = Path(tex_file)
                staged_tex.with_suffix(".pdf").write_bytes(pdf_bytes)
                staged_tex.with_suffix(".log").write_text("Output written on paper.pdf.\n", encoding="utf-8")
                rebuilt_rec = receipt_mod.Receipt(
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
                    source_date_epoch="1767225600",
                    platform=platform_key,
                    view_key="2" * 64,  # differs from recorded view_key
                    container=None,
                    inputs=(("paper.tex", _sha256(staged_tex.read_bytes())),),
                    pdf="paper.pdf",
                    pdf_sha256=_sha256(pdf_bytes),  # identical PDF bytes!
                    host_leaks=(),
                )
                return BuildOutcome(
                    returncode=0,
                    elapsed_seconds=0.05,
                    pdf_changed=True,
                    layout=BuildLayout.beside_source(str(staged_tex)),
                    receipt=rebuilt_rec,
                )

            with patch("texmini.build.run_tinytex_backend", side_effect=fake_backend):
                result = verify_mod.verify_document(tex)

            self.assertEqual(result.exit_code, 1)
            self.assertEqual(result.status, "mismatch")
            self.assertEqual(result.checks["pdf_sha256"].status, "pass")
            self.assertEqual(result.checks["receipt"].status, "fail")
            self.assertIn("view_key", result.message)
            self.assertIn("rebuilt PDF bytes matched", result.message)


if __name__ == "__main__":
    unittest.main()
