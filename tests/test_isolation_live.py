"""Live isolation gates against a real TinyTeX runtime and the pinned snapshot.

Skipped unless TEXMINI_LIVE_TESTS=1. Every runtime, state directory, and HOME
lives under a temporary directory (or TEXMINI_LIVE_WORKDIR); the user's real
~/.texmini is never used. Set TEXMINI_LIVE_ASSET_CACHE to a directory holding
the pinned TinyTeX archive to avoid downloading it once per runtime, and
TEXMINI_LIVE_REPORT to a JSON path to record the observed hashes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_reproducibility import _tree_digest  # noqa: E402
from texmini import build, lockfile, model, runtime, view  # noqa: E402

LIVE = os.environ.get("TEXMINI_LIVE_TESTS") == "1"
CANDIDATES = ("lipsum", "blindtext", "lastpage")
SOURCE_DATE_EPOCH = "1700000000"
PAPER_B = r"""\documentclass{article}
\usepackage{geometry}
\usepackage{natbib}
%(extra)s
\begin{document}
Isolation check \citep{knuth}. %(body)s
\bibliographystyle{plainnat}
\bibliography{refs}
\end{document}
"""
LUA_PAPER = r"""\documentclass{article}
\usepackage{fontspec}
\begin{document}
Locked Lua\TeX{} with \textbf{bold} and \emph{italic} Latin Modern.
\end{document}
"""
REFS = "@book{knuth, author={Donald Knuth}, title={The TeXbook}, year={1984}, publisher={AW}}\n"


def _cached_asset_download(cache: Path):
    original = runtime._download_runtime_asset

    def download(manifest, asset, destination, reporter):
        candidate = cache / asset.filename
        if candidate.is_file():
            digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
            if digest == asset.sha256:
                shutil.copyfile(candidate, destination)
                return
        original(manifest, asset, destination, reporter)

    return download


@unittest.skipUnless(LIVE, "set TEXMINI_LIVE_TESTS=1 to run live isolation gates")
@unittest.skipIf(
    os.name != "nt" and shutil.which("perl") is None, "TinyTeX needs Perl on POSIX"
)
class LiveIsolationGateTest(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        configured = os.environ.get("TEXMINI_LIVE_WORKDIR")
        if configured:
            self.work = Path(configured)
            if self.work.exists():
                view.remove_tree(self.work)
            self.work.mkdir(parents=True)
        else:
            self._temporary = tempfile.TemporaryDirectory(prefix="texmini-live-")
            self.addCleanup(self._temporary.cleanup)
            self.work = Path(self._temporary.name)
        self.report: dict[str, object] = {}

    def _home(self, label: str, *, state_dir: Path | None = None, link_mode: str | None = None):
        home = self.work / label
        home.mkdir(exist_ok=True)
        root = home / ".texmini" / "runtimes" / "tl-2026.08" / "TinyTeX"
        env = {
            "HOME": str(home),
            "TEXMINI_TINYTEX_ROOT": str(root),
            "TEXMINI_PACKAGE_MAP": str(root.parent / "package-map.json"),
            "SOURCE_DATE_EPOCH": SOURCE_DATE_EPOCH,
        }
        if state_dir is not None:
            env["TEXMINI_STATE_DIR"] = str(state_dir)
        if link_mode is not None:
            env["TEXMINI_LINK_MODE"] = link_mode
        stack = ExitStack()
        stack.enter_context(patch.dict(os.environ, env))
        for name in ("TEXMINI_REPOSITORY", "TEXMINI_ENGINE") + (
            () if state_dir is not None else ("TEXMINI_STATE_DIR",)
        ) + (() if link_mode is not None else ("TEXMINI_LINK_MODE",)):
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
        return root, stack

    def _build(
        self, project: Path, tex: str = "main.tex", engine: str = "pdflatex", **flags
    ) -> model.BuildOutcome:
        previous = Path.cwd()
        try:
            os.chdir(project)
            return build.run_tinytex_backend(
                engine, True, False, tex, [tex], **flags
            )
        finally:
            os.chdir(previous)

    def _paper(self, directory: Path, extra: str, body: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "main.tex").write_text(
            PAPER_B % {"extra": extra, "body": body}, encoding="utf-8"
        )
        (directory / "refs.bib").write_text(REFS, encoding="utf-8")
        return directory

    def test_live_isolation_gates(self) -> None:
        # --- Dirty machine: Paper A pollutes the shared runtime -------------
        dirty_root, stack = self._home("dirty")
        with stack:
            runtime.install_tinytex_runtime(dirty_root)
            record = view.load_baseline(dirty_root, dirty_root.parent, runtime.tinytex_platform_key())
            self.assertIsNotNone(record, "install must record the pristine baseline")
            package = next(name for name in CANDIDATES if name not in record.packages)
            self.report["package"] = package
            paper_a = self._paper(
                self.work / "paper-a", f"\\usepackage{{{package}}}", self._body(package)
            )
            outcome_a = self._build(paper_a)
            self.assertEqual(outcome_a.returncode, 0, "Paper A unlocked build")
            revisions, _ = runtime.parse_local_tlpdb(dirty_root)
            self.assertIn(package, revisions, "Paper A installed the package into the shared runtime")

            # Paper B locks without the package, then starts using it.
            paper_b = self._paper(self.work / "paper-b", "", "")
            outcome_lock = self._build(paper_b, lock=True)
            self.assertEqual(outcome_lock.returncode, 0, "Paper B --lock")
            lock = lockfile.load_lockfile(paper_b / "texmini.lock")
            self.assertNotIn(package, {p.name for p in lock.packages})
            self.report["paper_b_lock"] = [[p.name, p.revision] for p in lock.packages]
            self._paper(paper_b, f"\\usepackage{{{package}}}", self._body(package))

            before = _tree_digest(dirty_root)
            drift = self._build(paper_b, locked=True, reproducible=True)
            self.assertNotEqual(drift.returncode, 0)
            self.assertEqual(drift.failure_kind, model.FailureKind.LOCK_DRIFT, drift)
            self.report["gate1"] = {
                "returncode": drift.returncode,
                "failure_kind": drift.failure_kind.value,
                "missing_files": list(drift.missing_files),
            }
            self.assertEqual(_tree_digest(dirty_root), before, "gate 1 wrote to the shared runtime")

            # --- Gate 2: lock the package, build locked + reproducible --------
            locked = lockfile.load_lockfile(paper_b / "texmini.lock")
            lockfile.write_lockfile(
                paper_b / "texmini.lock",
                model.ProjectLock(
                    **{
                        **locked.__dict__,
                        "packages": tuple(
                            sorted(
                                (*locked.packages, model.LockedPackage(package, revisions[package])),
                                key=lambda p: p.name,
                            )
                        ),
                    }
                ),
            )
            dirty = self._build(paper_b, locked=True, reproducible=True)
            self.assertEqual(dirty.returncode, 0, "dirty locked build")
            dirty_pdf = hashlib.sha256((paper_b / "main.pdf").read_bytes()).hexdigest()
            self.assertEqual(_tree_digest(dirty_root), before, "gate 2 wrote to the shared runtime")
            dirty_view = dirty.runtime_view

        # Same dirty runtime, every link mode, separate state directories.
        link_modes = {}
        for mode in ("hardlink", "copy"):
            root, stack = self._home("dirty", state_dir=self.work / f"state-{mode}", link_mode=mode)
            with stack:
                outcome = self._build(paper_b, locked=True, reproducible=True)
                self.assertEqual(outcome.returncode, 0, mode)
                link_modes[mode] = hashlib.sha256((paper_b / "main.pdf").read_bytes()).hexdigest()
                self.assertEqual(_tree_digest(root), before, f"{mode} wrote to the shared runtime")

        # --- Brand-new clean runtime and state directory -----------------------
        clean_root, stack = self._home("clean")
        with stack:
            runtime.install_tinytex_runtime(clean_root)
            clean_before = _tree_digest(clean_root)
            clean_paper = self.work / "clean-paper-b"
            shutil.copytree(paper_b, clean_paper, ignore=shutil.ignore_patterns("main.*", "*.bbl"))
            (clean_paper / "main.tex").write_text((paper_b / "main.tex").read_text())
            clean = self._build(clean_paper, locked=True, reproducible=True)
            self.assertEqual(clean.returncode, 0, "clean locked build")
            clean_pdf = hashlib.sha256((clean_paper / "main.pdf").read_bytes()).hexdigest()
            self.assertEqual(_tree_digest(clean_root), clean_before, "clean locked build wrote to the runtime")
            clean_record = view.load_baseline(
                clean_root, clean_root.parent, runtime.tinytex_platform_key()
            )

        if "luatex" in clean_record.packages:
            self.report["lualatex"] = self._lualatex_gate()
        else:
            self.report["lualatex"] = "skipped: luatex is not in the baseline"

        self.report["gate2"] = {
            "dirty_pdf_sha256": dirty_pdf,
            "clean_pdf_sha256": clean_pdf,
            "dirty_view": dirty_view,
            "clean_view": clean.runtime_view,
            "link_mode_pdf_sha256": link_modes,
        }
        report_path = os.environ.get("TEXMINI_LIVE_REPORT")
        if report_path:
            Path(report_path).write_text(json.dumps(self.report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(self.report, indent=2))
        self.assertEqual(dirty_view, clean.runtime_view)
        self.assertEqual(dirty_pdf, clean_pdf)
        self.assertEqual(set(link_modes.values()), {dirty_pdf})

    def _lualatex_gate(self) -> dict[str, object]:
        """Locked lualatex needs a writable luaotfload cache outside the view."""
        paper = self.work / "lua-paper"
        paper.mkdir()
        (paper / "main.tex").write_text(LUA_PAPER, encoding="utf-8")
        flags = {"explicit_engine": "lualatex"}
        root, stack = self._home("clean")
        with stack:
            lock = self._build(paper, engine="lualatex", lock=True, **flags)
            self.assertEqual(lock.returncode, 0, "lualatex --lock")
            before = _tree_digest(root)
            pdfs = {}
            for label in ("default", "fresh"):
                state = root.parent if label == "default" else self.work / "state-lua-fresh"
                _root, inner = self._home("clean", state_dir=state)
                with inner:
                    for leftover in paper.glob("main.*"):
                        if leftover.name != "main.tex":
                            leftover.unlink()
                    outcome = self._build(
                        paper, engine="lualatex", locked=True, reproducible=True, **flags
                    )
                    self.assertEqual(outcome.returncode, 0, f"locked lualatex ({label}): {outcome}")
                    self.assertEqual(outcome.host_leaks, (), label)
                    caches = [
                        path for path in (state / "caches").iterdir()
                        if view._is_cache_directory(path)
                        and path.name.startswith(outcome.runtime_view[:32])
                    ]
                    self.assertEqual(len(caches), 1, label)
                    self.assertTrue(any((caches[0] / "luatex-cache").rglob("*.lu[ac]")), label)
                    pdfs[label] = hashlib.sha256((paper / "main.pdf").read_bytes()).hexdigest()
            self.assertEqual(_tree_digest(root), before, "locked lualatex wrote to the runtime")
        self.assertEqual(pdfs["default"], pdfs["fresh"], "lualatex across fresh state dirs")
        return {"pdf_sha256": pdfs, "view": outcome.runtime_view}

    @staticmethod
    def _body(package: str) -> str:
        return {
            "lipsum": r"\lipsum[1]",
            "blindtext": r"\blindtext",
            "lastpage": r"Page \thepage{} of \pageref{LastPage}.",
        }[package]


if __name__ == "__main__":
    unittest.main()
