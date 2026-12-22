"""Offline tests for `texmini verify` (Milestone 4).

The rebuild is replaced by a deterministic fake that derives the "PDF" from the
staged inputs, so every verification path runs without TeX or a container.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from texmini import build, cli, container, lockfile, model, receipt, verify  # noqa: E402
from texmini.container import ContainerEngine, ContainerError  # noqa: E402
from texmini.latexmk_policy import receipt_jobname  # noqa: E402
from texmini.reporting import Reporter  # noqa: E402

EPOCH = "1767225600"
IMAGE = "ghcr.io/alexmill/texmini@sha256:" + "a" * 64
DOCKER = ContainerEngine("docker", "/usr/bin/docker", rootless=False)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tree_digest(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): sha(path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def fake_pdf(directory: Path, inputs) -> bytes:
    """A stand-in PDF whose bytes depend on every staged input."""
    parts = [f"{name}:{sha((directory / name).read_bytes())}" for name in sorted(inputs)]
    return ("%PDF fake\n" + "\n".join(parts) + "\n").encode()


class QuietReporter(Reporter):
    def status(self, message: str) -> None:
        pass


class VerifyCase(unittest.TestCase):
    container_image: str | None = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        (self.root / ".git").mkdir(parents=True)
        (self.root / "generated").mkdir()
        (self.root / "paper.tex").write_text("\\input{generated/table-regression.tex}\n")
        (self.root / "generated" / "table-regression.tex").write_text("Dose & 0.434 \\\\\n")
        lock = model.ProjectLock(
            schema_version=1, texmini_version="0.7.0", snapshot_id="tl-2026.08",
            repository="https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
            tlpdb_sha256="f" * 64, tlpdb_path="tlpkg/texlive.tlpdb.xz", engine="pdflatex",
            shell_escape=False, packages=(model.LockedPackage("latex", 1),),
            container_image=self.container_image,
            container_platform="linux/amd64" if self.container_image else None,
        )
        lockfile.write_lockfile(self.root / "texmini.lock", lock)
        names = ("generated/table-regression.tex", "paper.tex")
        pdf = fake_pdf(self.root, names)
        (self.root / "paper.pdf").write_bytes(pdf)
        self.receipt = receipt.Receipt(
            texmini_version="0.7.0", document="paper.tex", jobname="paper", latexmk_args=(),
            latexmkrc=None, engine="pdflatex", shell_escape=False, snapshot_id="tl-2026.08",
            tlpdb_sha256="f" * 64, lock_sha256=receipt.sha256_file(self.root / "texmini.lock"),
            packages=(("latex", 1),), source_date_epoch=EPOCH,
            platform="linux-x86_64" if self.container_image else "darwin",
            container=(
                (("image", self.container_image), ("platform", "linux/amd64"))
                if self.container_image else None
            ),
            view_key=sha(repr((lock.snapshot_id, lock.engine, lock.packages)).encode()),
            inputs=tuple((name, sha((self.root / name).read_bytes())) for name in names),
            pdf="paper.pdf", pdf_sha256=sha(pdf),
        )
        receipt.write_receipt(self.root / "paper.receipt.json", self.receipt)
        self.calls: list[dict[str, object]] = []

    current_platform = "darwin"

    def rebuilt_receipt(self, stored, directory: Path, document: Path, names, pdf: bytes,
                        *, container=None, platform=None) -> receipt.Receipt:
        """The receipt an honest rebuild would write: derived from the staged
        lock, the staged files and this machine, never from the stored receipt
        (except the arguments verify replays: latexmk_args and the epoch)."""
        lock_path = document.parent / "texmini.lock"
        lock = lockfile.load_lockfile(lock_path)
        return receipt.Receipt(
            texmini_version="0.7.0", document=document.name,
            jobname=(
                receipt_jobname(stored.latexmk_args[0]) if stored.latexmk_args
                else Path(document.name).stem
            ),
            latexmk_args=stored.latexmk_args, latexmkrc=None, engine=lock.engine,
            shell_escape=lock.shell_escape, snapshot_id=lock.snapshot_id,
            tlpdb_sha256=lock.tlpdb_sha256, lock_sha256=receipt.sha256_file(lock_path),
            packages=tuple(sorted((p.name, p.revision) for p in lock.packages)),
            source_date_epoch=stored.source_date_epoch,
            platform=platform or self.current_platform,
            container=container,
            view_key=sha(repr((lock.snapshot_id, lock.engine, lock.packages)).encode()),
            inputs=tuple((n, sha((directory / n).read_bytes())) for n in names),
            pdf="paper.pdf", pdf_sha256=sha(pdf),
        )

    def fake_native(self, stored, cwd, document, staged_receipt, *, pdf_suffix=b"", **kwargs):
        self.calls.append({"cwd": cwd, "document": document, "files": tree_digest(cwd), **kwargs})
        directory = document.parent
        names = [name for name, _ in stored.inputs if (directory / name).is_file()]
        pdf = fake_pdf(directory, names) + pdf_suffix
        (directory / "paper.pdf").write_bytes(pdf)
        rebuilt = self.rebuilt_receipt(stored, directory, document, names, pdf)
        layout = model.BuildLayout(document, "paper", directory, directory,
                                   directory / "paper.pdf", directory / "paper.log")
        return model.BuildOutcome(0, 0.1, True, layout=layout, receipt=rebuilt)

    def verify(self, **kwargs) -> verify.VerifyResult:
        kwargs.setdefault("run_native", self.fake_native)
        kwargs.setdefault("platform_key", lambda: "darwin")
        return verify.verify_document(
            os.fspath(self.root / "paper.tex"), reporter=QuietReporter(False), **kwargs
        )


class NativeVerifyTests(VerifyCase):
    def test_intact_project_verifies_without_touching_it(self) -> None:
        before = tree_digest(self.root)
        result = self.verify()
        self.assertEqual((result.status, result.exit_code), ("verified", 0), result.message)
        self.assertEqual({c["status"] for c in result.to_dict()["checks"]}, {"pass"})
        self.assertEqual(tree_digest(self.root), before)
        staged = self.calls[0]["files"]
        self.assertEqual(
            sorted(staged),
            ["generated/table-regression.tex", "paper.tex", "texmini.lock"],
        )
        self.assertFalse(Path(self.calls[0]["cwd"]).exists(), "temporary rebuild was not removed")

    def test_changed_digit_in_a_generated_table_names_the_file(self) -> None:
        table = self.root / "generated" / "table-regression.tex"
        table.write_text(table.read_text().replace("0.434", "0.435"))
        result = self.verify()
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(
            [(m.kind, m.path) for m in result.mismatches],
            [("input_changed", "generated/table-regression.tex")],
        )
        self.assertEqual(result.checks["rebuild"].status, "skipped")
        self.assertEqual(self.calls, [], "verification must stop before rebuilding")
        self.assertIn("generated/table-regression.tex", result.message)

    def test_edited_source_and_missing_input_are_named(self) -> None:
        (self.root / "paper.tex").write_text("edited\n")
        (self.root / "generated" / "table-regression.tex").unlink()
        result = self.verify()
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(
            sorted((m.kind, m.path) for m in result.mismatches),
            [("input_changed", "paper.tex"), ("input_missing", "generated/table-regression.tex")],
        )

    def test_changed_lock_reports_fields(self) -> None:
        lock = lockfile.load_lockfile(self.root / "texmini.lock")
        lockfile.write_lockfile(
            self.root / "texmini.lock",
            replace(lock, packages=(model.LockedPackage("latex", 2),)),
        )
        result = self.verify()
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(
            [(m.kind, m.field, m.expected, m.actual) for m in result.mismatches],
            [("lock", "packages.latex", 1, 2)],
        )

    def test_pdf_on_disk_that_is_not_the_receipts_fails_and_absent_is_skipped(self) -> None:
        (self.root / "paper.pdf").write_bytes(b"%PDF other\n")
        result = self.verify()
        self.assertEqual((result.status, result.exit_code), ("mismatch", 1))
        self.assertEqual([m.kind for m in result.mismatches], ["pdf_on_disk"])
        (self.root / "paper.pdf").unlink()
        result = self.verify()
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.checks["pdf_on_disk"].status, "skipped")

    def test_rebuilt_pdf_divergence_and_platform_inconclusive(self) -> None:
        def diverging(*args, **kwargs):
            return self.fake_native(*args, pdf_suffix=b"x", **kwargs)

        result = self.verify(run_native=diverging)
        self.assertEqual((result.status, result.exit_code), ("mismatch", 1))
        self.assertEqual([m.kind for m in result.mismatches], ["pdf"])
        result = self.verify(run_native=diverging, platform_key=lambda: "linux-x86_64")
        self.assertEqual((result.status, result.exit_code), ("platform_mismatch", 3))
        self.assertIn("produced on darwin", result.message)
        self.assertIn("linux-x86_64", result.message)
        # A matching PDF verifies even across platforms.
        self.assertEqual(self.verify(platform_key=lambda: "linux-x86_64").exit_code, 0)

    def test_rebuild_failure_and_host_leaks(self) -> None:
        def failing(*args, **kwargs):
            return model.BuildOutcome(
                1, 0.1, False, failure_kind=model.FailureKind.ORDINARY,
                primary_error=model.PrimaryError("Undefined control sequence."),
            )

        result = self.verify(run_native=failing)
        self.assertEqual((result.status, result.exit_code), ("rebuild_failed", 1))
        self.assertIn("ordinary", result.message)

        def leaking(*args, **kwargs):
            return model.BuildOutcome(
                1, 0.1, False, failure_kind=model.FailureKind.HERMETIC_VIOLATION,
                host_leaks=("Loaded OS system font outside managed runtime: /Library/Fonts/X.ttf",),
            )

        result = self.verify(run_native=leaking)
        self.assertEqual((result.status, result.checks["host_leaks"].status), ("rebuild_failed", "fail"))

    def test_rebuild_reading_a_different_input_set_fails(self) -> None:
        def extra(stored, *args, **kwargs):
            outcome = self.fake_native(stored, *args, **kwargs)
            outcome.receipt = replace(
                outcome.receipt, inputs=(*outcome.receipt.inputs, ("new.tex", "a" * 64))
            )
            return outcome

        result = self.verify(run_native=extra)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual([(m.kind, m.path) for m in result.mismatches], [("input_new", "new.tex")])

    def test_temporary_directory_is_removed_on_interrupt_and_kept_on_request(self) -> None:
        def interrupted(*args, **kwargs):
            self.fake_native(*args, **kwargs)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.verify(run_native=interrupted)
        self.assertFalse(Path(self.calls[-1]["cwd"]).exists())
        result = self.verify(keep=True)
        self.assertTrue(Path(result.kept).is_dir())
        self.assertTrue(Path(result.rebuilt_pdf).is_file())
        import shutil

        shutil.rmtree(result.kept)

    def test_real_rebuild_call_uses_the_receipts_epoch_and_settings(self) -> None:
        captured = {}

        def backend(engine, auto_install, verbose, tex, args, started, reporter, **kwargs):
            captured.update(kwargs, engine=engine, tex=tex, args=args, cwd=Path.cwd())
            staged = self.calls_native_dir = Path.cwd()
            stored = self.receipt
            return self.fake_native(stored, staged, staged / tex, kwargs["receipt"])

        with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1"}), \
                patch.object(build, "run_tinytex_backend", side_effect=backend):
            result = verify.verify_document(
                os.fspath(self.root / "paper.tex"), reporter=QuietReporter(False),
                platform_key=lambda: "darwin", bundle=os.fspath(self.root / "b.tar"), offline=True,
            )
        self.assertEqual(result.exit_code, 0, result.message)
        self.assertEqual(captured["source_date_epoch"], EPOCH)
        self.assertTrue(captured["locked"] and captured["reproducible"])
        self.assertEqual((captured["engine"], captured["tex"], captured["args"]), ("pdflatex", "paper.tex", ["paper.tex"]))
        self.assertTrue(captured["offline"])
        self.assertEqual(captured["bundle"], os.fspath((self.root / "b.tar").resolve()))
        self.assertNotEqual(captured["cwd"].resolve(), self.root.resolve())


class HostileReceiptTests(VerifyCase):
    """A receipt is attacker-controlled: verify runs on other people's repos."""

    def edit_receipt(self, **changes) -> None:
        path = self.root / "paper.receipt.json"
        data = json.loads(path.read_text())
        data.update(changes)
        path.write_text(json.dumps(data))

    def test_edited_metadata_fields_are_cross_checked_after_the_rebuild(self) -> None:
        for name, value in (
            ("engine", "xelatex"),
            ("snapshot_id", "tl-2025.08"),
            ("packages", {"latex": 2}),
            ("shell_escape", True),
            ("view_key", "d" * 64),
        ):
            with self.subTest(field=name):
                receipt.write_receipt(self.root / "paper.receipt.json", self.receipt)
                self.edit_receipt(**{name: value})
                result = self.verify()
                self.assertEqual((result.status, result.exit_code), ("mismatch", 1), result.message)
                self.assertIn(name, [m.field for m in result.mismatches])
                self.assertIn(name, result.message)

    def test_platform_is_checked_when_the_rebuild_runs_on_the_receipts_platform(self) -> None:
        self.edit_receipt(platform="linux-arm64")
        # On darwin the rebuild cannot observe linux-arm64: the PDF verifies,
        # and the result says the platform claim itself was not checked.
        result = self.verify()
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.platform["platform_checked"])
        self.assertIn("was not itself checked", result.message)
        # On the claimed platform a different recorded platform is a mismatch.
        self.edit_receipt(platform="darwin", view_key="d" * 64)
        self.assertEqual(self.verify().exit_code, 1)

    def test_paths_that_leave_the_project_exit_2_without_reading_them(self) -> None:
        secret = Path(self._tmp.name) / "secret.txt"
        secret.write_text("host secret\n")
        secret_sha = sha(secret.read_bytes())
        data = json.loads((self.root / "paper.receipt.json").read_text())
        cases = {
            "input": {"inputs": {**data["inputs"], "../secret.txt": "0" * 64}},
            "pdf": {"pdf": "../secret.txt"},
            "latexmkrc": {"latexmkrc": "../secret.txt"},
            "deep": {"inputs": {**data["inputs"], "../../../../../../../../etc/hosts": "0" * 64}},
        }
        for label, change in cases.items():
            with self.subTest(case=label):
                receipt.write_receipt(self.root / "paper.receipt.json", self.receipt)
                self.edit_receipt(**change)
                result = self.verify()
                self.assertEqual((result.status, result.exit_code), ("error", 2), result.message)
                self.assertIn("outside the project", result.message)
                self.assertNotIn(secret_sha, verify.to_json(result))
                self.assertEqual(self.calls, [])

    def test_symlinked_input_leaving_the_project_exits_2(self) -> None:
        secret = Path(self._tmp.name) / "secret.txt"
        secret.write_text("host secret\n")
        link = self.root / "generated" / "table-regression.tex"
        link.unlink()
        link.symlink_to(secret)
        result = self.verify()
        self.assertEqual((result.status, result.exit_code), ("error", 2))
        self.assertIn("generated/table-regression.tex", result.message)
        self.assertNotIn(sha(secret.read_bytes()), verify.to_json(result))

    def test_hostile_latexmk_args_are_rejected_before_any_rebuild(self) -> None:
        for args in (
            ["-e", "system('touch pwned')"],
            ["-outdir=/tmp/escaped"],
            ["-outdir=../.."],
            ["-latexoption=-shell-escape"],
            ["-pdflatex=pdflatex -shell-escape %O %S"],
            ["-r", "evil.rc"],
            ["-usepretex=\\write18{x}"],
            ["-jobname=../escape"],
        ):
            with self.subTest(args=args):
                self.edit_receipt(latexmk_args=args)
                result = self.verify()
                self.assertEqual((result.status, result.exit_code), ("error", 2), result.message)
                self.assertIn("cannot record", result.message)
                self.assertEqual(self.calls, [])

    def test_exceptions_during_staging_or_rebuild_are_errors_not_tracebacks(self) -> None:
        def raising_texmini(*args, **kwargs):
            raise model.TexMiniError("Error: boom from the backend.")

        def raising_os(*args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "latexmk")

        for runner, text in ((raising_texmini, "boom"), (raising_os, "latexmk")):
            result = self.verify(run_native=runner)
            self.assertEqual((result.status, result.exit_code), ("error", 2))
            self.assertIn(text, result.message)

    def test_file_and_directory_with_the_same_input_name_is_invalid(self) -> None:
        data = json.loads((self.root / "paper.receipt.json").read_text())
        self.edit_receipt(inputs={**data["inputs"], "generated": "0" * 64})
        result = self.verify()
        self.assertEqual((result.status, result.exit_code), ("error", 2))


class CliVerifyTests(VerifyCase):
    def run_cli(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(verify, "_run_native", self.fake_native), \
                patch("texmini.runtime.tinytex_platform_key", return_value="darwin"), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_json_contract(self) -> None:
        code, stdout, _ = self.run_cli(["verify", "--json", os.fspath(self.root / "paper.tex")])
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        self.assertEqual(report["status"], "verified")
        self.assertEqual([c["name"] for c in report["checks"]], list(verify.CHECK_NAMES))
        table = self.root / "generated" / "table-regression.tex"
        table.write_text(table.read_text().replace("0.434", "0.435"))
        code, stdout, _ = self.run_cli(["verify", "--json", os.fspath(self.root / "paper.tex")])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["mismatches"][0]["path"], "generated/table-regression.tex")

    def test_usage_and_receipt_errors_exit_2(self) -> None:
        self.assertEqual(self.run_cli(["verify"])[0], 2)
        self.assertEqual(self.run_cli(["verify", "--bogus", "paper.tex"])[0], 2)
        (self.root / "paper.receipt.json").write_text("{not json")
        code, stdout, _ = self.run_cli(["verify", os.fspath(self.root / "paper.tex")])
        self.assertEqual(code, 2)
        (self.root / "paper.receipt.json").unlink()
        code, stdout, _ = self.run_cli(["verify", os.fspath(self.root / "paper.tex")])
        self.assertEqual(code, 2)
        self.assertIn("Receipt not found", stdout)

    def test_every_json_exit_path_prints_one_object(self) -> None:
        paper = os.fspath(self.root / "paper.tex")
        cases = [
            (["verify", "--json"], 2),
            (["verify", "--json", "--bogus", paper], 2),
            (["verify", "--json", "--receipt"], 2),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                code, stdout, _ = self.run_cli(argv)
                self.assertEqual(code, expected)
                report = json.loads(stdout)
                self.assertEqual((report["status"], report["exit_code"]), ("error", 2))

        def raising(*args, **kwargs):
            raise OSError(5, "Input/output error")

        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(verify, "_run_native", raising), \
                patch("texmini.runtime.tinytex_platform_key", return_value="darwin"), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["verify", "--json", paper])
        self.assertEqual(code, 2)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["status"], "error")
        self.assertIn("Input/output error", report["message"])

    def test_help_documents_exit_codes(self) -> None:
        code, stdout, _ = self.run_cli(["verify", "--help"])
        self.assertEqual(code, 0)
        for text in ("0  verified", "1  not verified", "2  usage", "3  inconclusive"):
            self.assertIn(text, stdout)


class ContainerVerifyTests(VerifyCase):
    container_image = IMAGE

    def fake_engine(self, argv):
        self.argv = argv
        mount = next(a for a in argv if a.startswith("type=bind,") and a.endswith("target=/work"))
        source = Path(mount.split("source=", 1)[1].split(",", 1)[0])
        workdir = argv[argv.index("-w") + 1]
        receipt_arg = next(a for a in argv if a.startswith("--receipt="))
        directory = source / os.path.relpath(workdir, "/work")
        target = directory / receipt_arg.split("=", 1)[1]
        document = directory / argv[-1]
        names = [name for name, _ in self.receipt.inputs]
        rebuilt = self.rebuilt_receipt(
            self.receipt, directory, document, names, fake_pdf(directory, names),
            container=self.receipt.container, platform="linux-x86_64",
        )
        receipt.write_receipt(target, rebuilt)
        return 0

    def test_container_receipt_is_rebuilt_in_its_image(self) -> None:
        with patch.object(container, "selinux_enforcing", return_value=False), \
                patch.object(container, "host_user_ids", return_value=(501, 20)):
            result = self.verify(run_engine=self.fake_engine, detect_engine=lambda: DOCKER)
        self.assertEqual(result.exit_code, 0, result.message)
        argv = self.argv
        self.assertEqual(argv[:6], ["/usr/bin/docker", "run", "--rm", "--init", "--platform", "linux/amd64"])
        self.assertIn(f"SOURCE_DATE_EPOCH={EPOCH}", argv)
        self.assertIn(f"{container.IMAGE_ENV}={IMAGE}", argv)
        tail = argv[argv.index(IMAGE) + 1:]
        self.assertEqual(tail[:2], ["--locked", "--reproducible"])
        self.assertEqual(tail[-1], "paper.tex")
        self.assertEqual(self.calls, [], "a container receipt must not be rebuilt natively")

    def test_missing_engine_is_inconclusive(self) -> None:
        def no_engine():
            raise ContainerError("Error: --container needs Docker or Podman.")

        result = self.verify(detect_engine=no_engine)
        self.assertEqual((result.status, result.exit_code), ("platform_mismatch", 3))
        self.assertIn(IMAGE, result.message)
        self.assertEqual(self.calls, [])

    def test_failed_container_rebuild(self) -> None:
        with patch.object(container, "selinux_enforcing", return_value=False):
            result = self.verify(run_engine=lambda argv: 1, detect_engine=lambda: DOCKER)
        self.assertEqual((result.status, result.exit_code), ("rebuild_failed", 1))


if __name__ == "__main__":
    unittest.main()
