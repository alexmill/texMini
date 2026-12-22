"""Live end-to-end gate for examples/reproducible-paper (Milestone 4, Gate 3).

Skipped unless TEXMINI_LIVE_TESTS=1. Two independent clean runs, each with its
own copy of the example (tracked results removed), its own uv cache and
virtual environment, and its own fresh TeX runtime, regenerate the ledger,
tables, figure, receipt, and PDF. Every hash must match across the runs and
the committed files, `texmini verify` must pass, and a one-digit edit to a
generated table must fail verification naming that file.

Needs network access for uv (PyPI) and the snapshot mirror, `uv` on PATH, and
Perl on POSIX. Set TEXMINI_LIVE_ASSET_CACHE to a directory holding the pinned
TinyTeX archive to avoid downloading it per runtime, TEXMINI_LIVE_WORKDIR to
keep the work tree, and TEXMINI_LIVE_REPORT to a JSON path for the hashes.
The committed PDF and receipt are compared only on the platform that produced
them (the receipt's `platform`).
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_isolation_live import _cached_asset_download  # noqa: E402
from texmini import cli, runtime, view  # noqa: E402

LIVE = os.environ.get("TEXMINI_LIVE_TESTS") == "1"
EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "reproducible-paper"
EPOCH = "1767225600"
TRACKED_RESULTS = (
    "generated/results.tex",
    "generated/table-regression.tex",
    "generated/fig-dose-response.pdf",
    "pubdata.toml",
    "paper.receipt.json",
    "paper.pdf",
)
SOURCES = (".python-version", "pyproject.toml", "uv.lock", "texmini.lock", "paper.tex",
           "data", "analysis")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(LIVE, "set TEXMINI_LIVE_TESTS=1 to run the live end-to-end paper gate")
@unittest.skipUnless(shutil.which("uv"), "uv is required")
@unittest.skipIf(os.name != "nt" and shutil.which("perl") is None, "TinyTeX needs Perl on POSIX")
class LiveReproduciblePaperTest(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        configured = os.environ.get("TEXMINI_LIVE_WORKDIR")
        if configured:
            self.work = Path(configured)
            if self.work.exists():
                view.remove_tree(self.work)
            self.work.mkdir(parents=True)
        else:
            temporary = tempfile.TemporaryDirectory(prefix="texmini-paper-live-")
            self.addCleanup(temporary.cleanup)
            self.work = Path(temporary.name)

    def _texmini(self, home: Path, project: Path, argv: list[str]) -> tuple[int, str, str]:
        root = home / ".texmini" / "runtimes" / "tl-2026.08" / "TinyTeX"
        env = {
            "HOME": str(home),
            "TEXMINI_TINYTEX_ROOT": str(root),
            "TEXMINI_PACKAGE_MAP": str(root.parent / "package-map.json"),
            "SOURCE_DATE_EPOCH": EPOCH,
            "TZ": "UTC",
        }
        stdout, stderr = io.StringIO(), io.StringIO()
        previous = Path.cwd()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, env))
            for name in ("TEXMINI_REPOSITORY", "TEXMINI_ENGINE", "TEXMINI_STATE_DIR",
                         "TEXMINI_LINK_MODE", "TEXMINI_IN_CONTAINER"):
                os.environ.pop(name, None)
            stack.enter_context(patch("pathlib.Path.home", return_value=home))
            cache = os.environ.get("TEXMINI_LIVE_ASSET_CACHE")
            if cache:
                stack.enter_context(
                    patch(
                        "texmini.runtime._download_runtime_asset",
                        side_effect=_cached_asset_download(Path(cache)),
                    )
                )
            stack.enter_context(contextlib.redirect_stdout(stdout))
            stack.enter_context(contextlib.redirect_stderr(stderr))
            os.chdir(project)
            try:
                code = cli.main(argv)
            finally:
                os.chdir(previous)
        return code, stdout.getvalue(), stderr.getvalue()

    def _run(self, label: str) -> dict[str, str]:
        run = self.work / label
        project = run / "reproducible-paper"
        project.mkdir(parents=True)
        for name in SOURCES:
            source = EXAMPLE / name
            if source.is_dir():
                shutil.copytree(source, project / name, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(source, project / name)
        (project / ".git").mkdir()  # the copy is its own project boundary
        for name in TRACKED_RESULTS:
            self.assertFalse((project / name).exists(), name)

        env = {
            **os.environ,
            "UV_CACHE_DIR": str(run / "uv-cache"),
            "UV_PROJECT_ENVIRONMENT": str(run / "venv"),
            "SOURCE_DATE_EPOCH": EPOCH,
            "PYTHONHASHSEED": "0",
            "TZ": "UTC",
            "MPLBACKEND": "Agg",
            "MPLCONFIGDIR": str(run / "mplconfig"),
        }
        env.pop("VIRTUAL_ENV", None)
        analysis = subprocess.run(
            ["uv", "run", "--frozen", "python", "analysis/run.py"],
            cwd=project, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(analysis.returncode, 0, analysis.stdout + analysis.stderr)

        home = run / "home"
        home.mkdir()
        code, out, err = self._texmini(
            home, project, ["--locked", "--reproducible", "--receipt", "paper.tex"]
        )
        self.assertEqual(code, 0, out + err)
        ledger = subprocess.run(
            ["uv", "run", "--frozen", "python", "analysis/check_ledger.py"],
            cwd=project, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(ledger.returncode, 0, ledger.stdout + ledger.stderr)

        code, out, err = self._texmini(home, project, ["verify", "--json", "paper.tex"])
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["status"], "verified")

        hashes = {name: sha(project / name) for name in TRACKED_RESULTS}
        hashes["receipt.platform"] = json.loads((project / "paper.receipt.json").read_text())["platform"]
        self.project = project
        self.home = home
        return hashes

    def test_two_clean_runs_reproduce_the_committed_paper(self) -> None:
        first = self._run("run-a")
        first_project, first_home = self.project, self.home
        second = self._run("run-b")
        self.assertEqual(first, second)

        committed = {name: sha(EXAMPLE / name) for name in TRACKED_RESULTS}
        receipt_platform = json.loads((EXAMPLE / "paper.receipt.json").read_text())["platform"]
        platform_independent = ("generated/results.tex", "generated/table-regression.tex",
                                "generated/fig-dose-response.pdf", "pubdata.toml")
        for name in platform_independent:
            self.assertEqual(first[name], committed[name], name)
        if runtime.tinytex_platform_key() == receipt_platform:
            for name in ("paper.receipt.json", "paper.pdf"):
                self.assertEqual(first[name], committed[name], name)

        # Gate 2 on a real build: one changed digit fails, naming the file.
        table = first_project / "generated" / "table-regression.tex"
        table.write_text(table.read_text().replace("0.434", "0.435"))
        code, out, err = self._texmini(first_home, first_project, ["verify", "--json", "paper.tex"])
        self.assertEqual(code, 1, out + err)
        report = json.loads(out)
        self.assertEqual(
            [(m["kind"], m["path"]) for m in report["mismatches"]],
            [("input_changed", "generated/table-regression.tex")],
        )

        destination = os.environ.get("TEXMINI_LIVE_REPORT")
        if destination:
            Path(destination).write_text(
                json.dumps({"run_a": first, "run_b": second, "committed": committed},
                           indent=2, sort_keys=True) + "\n"
            )


if __name__ == "__main__":
    unittest.main()
