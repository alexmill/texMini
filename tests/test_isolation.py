"""Offline tests for isolated, per-lockfile TeX views (Milestone 1)."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import tarfile
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_reproducibility import (  # noqa: E402
    _container,
    _offline_tlnet,
    _tree_digest,
    _write_fake_managed_runtime,
    _write_fake_snapshot,
)
from texmini import __version__, build, cli, lockfile, model, reporting, view  # noqa: E402
from texmini.model import BuildLayout  # noqa: E402

BASE_PACKAGES = {
    "geometry": (54080, ["texmf-dist/tex/latex/geometry/geometry.sty"]),
    "latex": (79618, ["texmf-dist/tex/latex/base/article.cls"]),
}
SYNTH_STY = "tex/latex/synthpkg/synthpkg.sty"
REPOSITORY = "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet"


def _lock(packages, repository=REPOSITORY, tlpdb_sha256=None, engine="pdflatex"):
    return model.ProjectLock(
        schema_version=1,
        texmini_version=__version__,
        snapshot_id="tl-2026.08",
        repository=repository,
        tlpdb_sha256=tlpdb_sha256,
        tlpdb_path="tlpkg/texlive.tlpdb.xz",
        engine=engine,
        shell_escape=False,
        packages=tuple(model.LockedPackage(name, rev) for name, rev in packages),
    )


def _view_fingerprint(view_root: Path) -> bytes:
    """A stand-in "PDF": the exact TeX-visible content of a view."""
    digest = hashlib.sha256()
    for tree in ("texmf-dist", "texmf-var", "bin"):
        base = view_root / tree
        for path in sorted(base.rglob("*")) if base.exists() else ():
            if path.is_dir() and not path.is_symlink():
                continue
            rel = path.relative_to(view_root).as_posix()
            digest.update(rel.encode() + b"\0")
            if path.exists():
                digest.update(path.read_bytes())
    return b"%PDF-1.5\n" + digest.hexdigest().encode() + b"\n"


def _kpsewhich_in_view(root, tex_file, env=None, source_files=None, **_kwargs):
    names = list(source_files or [])
    available = {path.name for path in Path(root).rglob("*")}
    return [name for name in names if Path(name).name not in available]


class _Project:
    def __init__(self, directory: Path, name: str, body: str) -> None:
        self.dir = directory / name
        self.dir.mkdir(parents=True)
        (self.dir / "main.tex").write_text(
            "\\documentclass{article}\n" + body + "\\begin{document}x\\end{document}\n",
            encoding="utf-8",
        )

    def build_locked(self, root: Path, *, extra_env=None, reproducible=True):
        compiled: list[Path] = []

        def fake_compile(_engine, _args, compile_root, **_kwargs):
            compile_root = Path(compile_root)
            compiled.append(compile_root)
            log = self.dir / "main.log"
            if not (compile_root / "texmf-dist" / SYNTH_STY).is_file() and "synthpkg" in (
                self.dir / "main.tex"
            ).read_text():
                log.write_text(
                    "! LaTeX Error: File `synthpkg.sty' not found.\n", encoding="utf-8"
                )
                return SimpleNamespace(returncode=1, stdout="failed")
            (self.dir / "main.pdf").write_bytes(_view_fingerprint(compile_root))
            log.write_text("Output written on main.pdf.\n", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="")

        env = {"TEXMINI_TINYTEX_ROOT": str(root), "TEXMINI_ALLOW_LOCAL_HTTP": "1"}
        env.update(extra_env or {})
        previous = Path.cwd()
        try:
            os.chdir(self.dir)
            with (
                patch.dict(os.environ, env),
                patch("texmini.runtime.run_command", side_effect=AssertionError("no tlmgr")),
                patch("texmini.build.install_tinytex_packages") as install,
                patch(
                    "texmini.build.missing_tinytex_source_files",
                    side_effect=_kpsewhich_in_view,
                ),
                patch(
                    "texmini.build.resolve_build_layout",
                    return_value=build.default_build_layout("main.tex"),
                ),
                patch("texmini.build.runtime_supports_layout_hook", return_value=False),
                patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                outcome = build.run_tinytex_backend(
                    "pdflatex", True, False, "main.tex", ["main.tex"],
                    locked=True, reproducible=reproducible,
                )
            install.assert_not_called()
        finally:
            os.chdir(previous)
        return outcome, compiled


def _pollute_with_synthpkg(root: Path) -> None:
    """Simulate Paper A's unlocked build installing synthpkg into the shared runtime."""
    sty = root / "texmf-dist" / SYNTH_STY
    sty.parent.mkdir(parents=True, exist_ok=True)
    sty.write_text("% synthpkg r7\n", encoding="utf-8")
    tlpdb = root / "tlpkg" / "texlive.tlpdb"
    tlpdb.write_text(
        tlpdb.read_text(encoding="utf-8")
        + f"\nname synthpkg\ncategory Package\nrevision 7\nrunfiles size=1\n texmf-dist/{SYNTH_STY}\n",
        encoding="utf-8",
    )


class IsolationGateTest(unittest.TestCase):
    def test_gate1_dirty_machine_omitted_package_is_lock_drift(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtimes" / "tl-2026.08" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            _pollute_with_synthpkg(root)
            self.assertTrue((root / "texmf-dist" / SYNTH_STY).is_file())

            paper_b = _Project(base, "paper-b", "\\usepackage{synthpkg}\n")
            lockfile.write_lockfile(
                paper_b.dir / "texmini.lock", _lock([("geometry", 54080)])
            )
            before = _tree_digest(root)
            outcome, compiled = paper_b.build_locked(root)

            self.assertEqual(outcome.returncode, 1)
            self.assertEqual(outcome.failure_kind, model.FailureKind.LOCK_DRIFT)
            self.assertIn("synthpkg.sty", outcome.missing_files)
            # The compile ran inside the isolated view, which lacks Paper A's package.
            self.assertTrue(compiled)
            self.assertNotEqual(compiled[0], root)
            self.assertFalse((compiled[0] / "texmf-dist" / SYNTH_STY).exists())
            self.assertTrue((compiled[0] / "texmf-dist/tex/latex/geometry/geometry.sty").is_file())
            self.assertEqual(_tree_digest(root), before)
            errors = io.StringIO()
            with redirect_stderr(errors):
                reporting.report_failure(outcome, "main.tex", True, reporting.Reporter())
            self.assertIn("synthpkg.sty", errors.getvalue())

    def test_gate2_locked_parity_between_dirty_and_brand_new_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            tlpdb_sha = _write_fake_snapshot(
                base / "mirror" / "tlnet",
                {"synthpkg": (7, {SYNTH_STY: b"% synthpkg r7\n"})},
            )
            results = []
            with _offline_tlnet(base / "mirror") as server:
                for label, dirty in (("dirty", True), ("clean", False)):
                    home = base / label
                    root = home / "runtimes" / "tl-2026.08" / "TinyTeX"
                    _write_fake_managed_runtime(root, packages=BASE_PACKAGES, tlpdb_sha256=tlpdb_sha)
                    if dirty:
                        _pollute_with_synthpkg(root)
                    paper = _Project(home, "paper-b", "\\usepackage{synthpkg}\n")
                    with patch.dict(os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}):
                        lockfile.write_lockfile(
                            paper.dir / "texmini.lock",
                            _lock(
                                [("geometry", 54080), ("synthpkg", 7)],
                                repository=server.url,
                                tlpdb_sha256=tlpdb_sha,
                            ),
                        )
                    before = _tree_digest(root)
                    outcome, compiled = paper.build_locked(root)
                    self.assertEqual(outcome.returncode, 0, label)
                    self.assertEqual(_tree_digest(root), before, label)
                    results.append(
                        (
                            hashlib.sha256((paper.dir / "main.pdf").read_bytes()).hexdigest(),
                            outcome.runtime_view,
                            compiled[0],
                        )
                    )
            (dirty_pdf, dirty_key, dirty_view), (clean_pdf, clean_key, clean_view) = results
            self.assertEqual(dirty_pdf, clean_pdf)
            self.assertEqual(dirty_key, clean_key)
            self.assertNotEqual(dirty_view, clean_view)
            self.assertTrue((clean_view / "texmf-dist" / SYNTH_STY).is_file())

    def test_missing_store_entry_with_no_install_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            paper = _Project(base, "paper", "")
            lockfile.write_lockfile(paper.dir / "texmini.lock", _lock([("synthpkg", 7)]))
            previous = Path.cwd()
            try:
                os.chdir(paper.dir)
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    patch(
                        "texmini.build.resolve_build_layout",
                        return_value=build.default_build_layout("main.tex"),
                    ),
                    patch(
                        "urllib.request.urlopen", side_effect=AssertionError("no network")
                    ),
                ):
                    outcome = build.run_tinytex_backend(
                        "pdflatex", False, False, "main.tex", ["main.tex"], locked=True
                    )
            finally:
                os.chdir(previous)
            self.assertEqual(outcome.failure_kind, model.FailureKind.DISABLED)
            self.assertIn("synthpkg", outcome.primary_error.message)

    def test_unwritable_state_dir_names_the_variable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            paper = _Project(base, "paper", "")
            lockfile.write_lockfile(paper.dir / "texmini.lock", _lock([]))
            blocker = base / "not-a-directory"
            blocker.write_text("x", encoding="utf-8")
            previous = Path.cwd()
            try:
                os.chdir(paper.dir)
                with (
                    patch.dict(
                        os.environ,
                        {"TEXMINI_TINYTEX_ROOT": str(root), "TEXMINI_STATE_DIR": str(blocker / "state")},
                    ),
                    self.assertRaisesRegex(model.TexMiniError, "TEXMINI_STATE_DIR"),
                ):
                    build.run_tinytex_backend(
                        "pdflatex", True, False, "main.tex", ["main.tex"], locked=True
                    )
            finally:
                os.chdir(previous)

    def test_state_dir_override_moves_views_and_store(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            paper = _Project(base, "paper", "")
            lockfile.write_lockfile(paper.dir / "texmini.lock", _lock([("geometry", 54080)]))
            state = base / "elsewhere" / "state"
            outcome, compiled = paper.build_locked(
                root, extra_env={"TEXMINI_STATE_DIR": str(state)}
            )
            self.assertEqual(outcome.returncode, 0)
            self.assertTrue(compiled[0].is_relative_to(state / "views"))
            self.assertFalse((base / "runtime" / "views").exists())


class ViewCompositionTest(unittest.TestCase):
    def _baseline(self, base: Path) -> tuple[Path, view.BaselineRecord]:
        root = base / "runtime" / "TinyTeX"
        _write_fake_managed_runtime(root, packages=BASE_PACKAGES, baseline=False)
        (root / "texmf-var" / "web2c" / "pdftex").mkdir(parents=True)
        (root / "texmf-var" / "web2c" / "pdftex" / "pdflatex.fmt").write_bytes(b"fmt")
        (root / "texmf-var" / "web2c" / "pdftex" / "pdflatex.log").write_text("log")
        (root / "texmf-var" / "luatex-cache").mkdir()
        (root / "texmf-var" / "luatex-cache" / "names.lua").write_text("cache")
        updmap = root / "texmf-dist" / "web2c" / "updmap.cfg"
        updmap.parent.mkdir(parents=True)
        updmap.write_text("Map lm.map\n", encoding="utf-8")
        record = view.capture_baseline(root, root / view.BASELINE_DIR_NAME, "darwin")
        return root, record

    def test_baseline_capture_records_digests_and_pristine_generated_state(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root, record = self._baseline(Path(directory))
            self.assertIn("texmf-dist/tex/latex/geometry/geometry.sty", record.files)
            self.assertIn("texmf-var/web2c/pdftex/pdflatex.fmt", record.generated)
            self.assertNotIn("texmf-var/web2c/pdftex/pdflatex.log", record.generated)
            self.assertNotIn("texmf-var/luatex-cache/names.lua", record.generated)
            # Rewritten by tlmgr later, so taken from the pristine copy instead.
            self.assertIn("texmf-dist/web2c/updmap.cfg", record.generated)
            self.assertNotIn("texmf-dist/web2c/updmap.cfg", record.files)
            updmap = root / "texmf-dist" / "web2c" / "updmap.cfg"
            updmap.write_text("Map lm.map\nMap newtx.map\n", encoding="utf-8")
            again = view.load_baseline(root, root.parent, "darwin")
            self.assertEqual(
                (again.generated_root / "texmf-dist/web2c/updmap.cfg").read_text(),
                "Map lm.map\n",
            )

    def _compose(self, base: Path, root: Path, record, entries=(), link_mode=None, state=None):
        return view.ensure_view(
            root, state or root.parent, record, entries,
            snapshot_id="tl-2026.08", engine="pdflatex",
            reporter=reporting.Reporter(), link_mode=link_mode,
        )

    def test_view_layout_ls_r_cnf_and_environment(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, record = self._baseline(base)
            _pollute_with_synthpkg(root)
            with redirect_stdout(io.StringIO()):
                built = self._compose(base, root, record, link_mode="symlink")
            self.assertFalse((built.path / "texmf-dist" / SYNTH_STY).exists())
            ls_r = (built.path / "texmf-dist" / "ls-R").read_text().splitlines()
            self.assertEqual(ls_r[0], "% ls-R -- filename database for kpathsea; do not change this line.")
            self.assertIn("./tex/latex/geometry:", ls_r)
            self.assertIn("geometry.sty", ls_r)
            self.assertNotIn("synthpkg.sty", ls_r)
            self.assertIn("ls-R", (built.path / "texmf-config" / "ls-R").read_text())
            cnf = (built.path / "web2c" / "texmf.cnf").read_text()
            self.assertIn(f"TEXMFROOT = {built.path.as_posix()}\n", cnf)
            self.assertIn("TEXMFAUXTREES = {}\n", cnf)
            self.assertIn("max_print_line = 10000\n", cnf)
            fmt = built.path / "texmf-var" / "web2c" / "pdftex" / "pdflatex.fmt"
            self.assertEqual(fmt.read_bytes(), b"fmt")
            self.assertFalse((built.path / "texmf-var/web2c/pdftex/pdflatex.log").exists())
            with patch.dict(
                os.environ,
                {"TEXINPUTS": "/host/tex//:", "TEXMFHOME": "/host/texmf", "BIBINPUTS": "/b", "OSFONTDIR": "/f"},
            ):
                env = view.view_env(built.path)
            for name in ("TEXINPUTS", "TEXMFHOME", "BIBINPUTS", "OSFONTDIR"):
                self.assertNotIn(name, env)
            self.assertEqual(
                env["TEXMFCNF"].split(os.pathsep),
                [str(built.path / "web2c"), str(built.path / "texmf-dist" / "web2c")],
            )
            self.assertTrue(env["PATH"].startswith(str(built.path / "bin")))
            self.assertNotIn(str(root / "bin"), env["PATH"])

    def test_link_mode_fallback_produces_identical_views(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, record = self._baseline(base)
            fingerprints = {}
            real_link = os.link

            def no_symlink(*_args, **_kwargs):
                raise OSError(errno.EPERM, "symlinks need privileges")

            def no_link(*_args, **_kwargs):
                raise OSError(errno.EPERM, "hard links unavailable")

            scenarios = {
                "symlink": (),
                "hardlink": (patch("os.symlink", side_effect=no_symlink),),
                "copy": (
                    patch("os.symlink", side_effect=no_symlink),
                    patch("os.link", side_effect=no_link),
                ),
            }
            for expected, patches in scenarios.items():
                state = base / f"state-{expected}"
                with redirect_stdout(io.StringIO()):
                    for active in patches:
                        active.start()
                    try:
                        built = self._compose(base, root, record, state=state)
                    finally:
                        for active in patches:
                            active.stop()
                self.assertEqual(built.link_mode, expected)
                fingerprints[expected] = (
                    _view_fingerprint(built.path),
                    (built.path / "texmf-dist" / "ls-R").read_text(),
                    built.key,
                )
                sample = built.path / "texmf-dist/tex/latex/geometry/geometry.sty"
                self.assertEqual(sample.is_symlink(), expected == "symlink")
            self.assertIs(os.link, real_link)
            self.assertEqual(len(set(fingerprints.values())), 1)

    def test_forced_link_mode_and_invalid_value(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            with patch.dict(os.environ, {"TEXMINI_LINK_MODE": "copy"}):
                self.assertEqual(view.choose_link_mode(target), "copy")
            with (
                patch.dict(os.environ, {"TEXMINI_LINK_MODE": "junction"}),
                self.assertRaisesRegex(model.TexMiniError, "TEXMINI_LINK_MODE"),
            ):
                view.choose_link_mode(target)

    def test_concurrent_creation_reuses_winner_and_ignores_partial_views(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, record = self._baseline(base)
            key = view.view_key(record, (), snapshot_id="tl-2026.08", engine="pdflatex")
            partial = view.view_directory(root.parent, key, root, "symlink")
            partial.mkdir(parents=True)  # leftover without a completion marker
            (partial / "stray.txt").write_text("partial", encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                recovered = self._compose(base, root, record, link_mode="symlink")
            self.assertEqual(recovered.path, partial)
            self.assertFalse((partial / "stray.txt").exists())
            view.remove_tree(partial)
            real_rename = os.rename
            winner: list[Path] = []

            def racing_rename(source, destination):
                if Path(destination).parent.name == "views" and not winner:
                    winner.append(Path(destination))
                    real_rename(source, destination)  # the other process wins...
                    raise OSError(errno.ENOTEMPTY, "exists")  # ...and we lose
                return real_rename(source, destination)

            with redirect_stdout(io.StringIO()), patch("os.rename", side_effect=racing_rename):
                built = self._compose(base, root, record, link_mode="symlink")
            self.assertEqual(built.path, winner[0])
            self.assertTrue((built.path / view.VIEW_MARKER).is_file())

    def test_view_key_is_order_insensitive_and_input_sensitive(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _, record = self._baseline(Path(directory))
            a = SimpleNamespace(name="a", revision=1, sha512="1" * 128)
            b = SimpleNamespace(name="b", revision=2, sha512="2" * 128)
            key = lambda entries, engine="pdflatex": view.view_key(  # noqa: E731
                record, entries, snapshot_id="tl-2026.08", engine=engine
            )
            self.assertEqual(key([a, b]), key([b, a]))
            self.assertNotEqual(key([a]), key([a, b]))
            self.assertNotEqual(key([a]), key([a], engine="lualatex"))
            changed = SimpleNamespace(name="a", revision=1, sha512="3" * 128)
            self.assertNotEqual(key([a]), key([changed]))

    def test_shared_runtime_mutation_in_every_link_mode(self) -> None:
        relative = "texmf-dist/tex/latex/geometry/geometry.sty"
        for mode in view.LINK_MODES:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                root, record = self._baseline(base)
                pristine = base / "pristine"
                shutil.copytree(root, pristine, symlinks=True)
                with redirect_stdout(io.StringIO()):
                    first = self._compose(base, root, record, link_mode=mode)
                # In-place rewrite of the shared file (same inode).
                source = root / relative
                with open(source, "r+b") as handle:
                    handle.write(b"% CORRUPTED")
                if mode == "copy":
                    # The copied view is self-contained: no false failure.
                    with redirect_stdout(io.StringIO()):
                        again = self._compose(base, root, record, link_mode=mode)
                    self.assertEqual(again.path, first.path)
                    self.assertTrue((again.path / relative).read_bytes().startswith(b"% geometry"))
                    # Corrupting the view itself is detected and rebuilt.
                    target = again.path / relative
                    os.chmod(target, 0o644)
                    target.write_bytes(b"% VIEW CORRUPTED\n")
                    view.remove_tree(root)
                    shutil.copytree(pristine, root, symlinks=True)
                    with redirect_stdout(io.StringIO()):
                        rebuilt = self._compose(base, root, record, link_mode=mode)
                    self.assertTrue((rebuilt.path / relative).read_bytes().startswith(b"% geometry"))
                    continue
                with (
                    redirect_stdout(io.StringIO()),
                    self.assertRaisesRegex(model.TexMiniError, "geometry.sty no longer matches"),
                ):
                    self._compose(base, root, record, link_mode=mode)
                # Recreating the runtime yields a clean view, never the corrupted one.
                view.remove_tree(root)
                shutil.copytree(pristine, root, symlinks=True)
                with redirect_stdout(io.StringIO()):
                    recovered = self._compose(base, root, record, link_mode=mode)
                self.assertTrue((recovered.path / relative).read_bytes().startswith(b"% geometry"))

    def test_runtimes_sharing_a_state_dir_never_share_symlink_views(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, record = self._baseline(base)
            other = base / "other" / "TinyTeX"
            shutil.copytree(root, other, symlinks=True)
            state = base / "shared-state"
            relative = "texmf-dist/tex/latex/geometry/geometry.sty"
            with redirect_stdout(io.StringIO()):
                first = self._compose(base, root, record, link_mode="symlink", state=state)
                second = self._compose(base, other, record, link_mode="symlink", state=state)
            self.assertEqual(first.key, second.key)
            self.assertNotEqual(first.path, second.path)
            self.assertEqual(os.path.realpath(first.path / relative), os.path.realpath(root / relative))
            self.assertEqual(os.path.realpath(second.path / relative), os.path.realpath(other / relative))
            # Mutating the first runtime does not affect the second's verification.
            with open(root / relative, "r+b") as handle:
                handle.write(b"% CORRUPTED")
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    self._compose(base, other, record, link_mode="symlink", state=state).path,
                    second.path,
                )

    def test_incomplete_markers_are_rebuilt_not_crashed_on(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, record = self._baseline(base)
            with redirect_stdout(io.StringIO()):
                built = self._compose(base, root, record, link_mode="symlink")
            marker = built.path / view.VIEW_MARKER
            data = json.loads(marker.read_text())
            del data["key"]
            marker.write_text(json.dumps(data))
            with redirect_stdout(io.StringIO()):
                rebuilt = self._compose(base, root, record, link_mode="symlink")
            self.assertEqual(json.loads((rebuilt.path / view.VIEW_MARKER).read_text())["key"], built.key)
            store_entry = base / "state" / "store" / "x-r1-abc"
            store_entry.mkdir(parents=True)
            (store_entry / view.STORE_MARKER).write_text(json.dumps({"schema_version": 1}))
            self.assertIsNone(view._load_store_entry(store_entry))

    def test_baseline_capture_is_publish_once_under_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES, baseline=False)
            destination = base / "state" / "baseline" / "darwin"
            barrier = threading.Barrier(6)

            def capture(_):
                barrier.wait()
                return view.capture_baseline(root, destination, "darwin")

            with ThreadPoolExecutor(6) as pool:
                records = list(pool.map(capture, range(6)))
            self.assertEqual({record.digest for record in records}, {records[0].digest})
            self.assertEqual(
                [p.name for p in destination.parent.iterdir()], ["darwin"]
            )

    def test_execute_directives_trigger_tex_live_generators(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, record = self._baseline(base)

            def entry(name, executes):
                path = base / "store" / name
                (path / "texmf-dist" / "tex").mkdir(parents=True)
                (path / "texmf-dist" / "tex" / f"{name}.sty").write_text(name)
                return view.StoreEntry(
                    path, name, 1, name[0] * 128,
                    (f"texmf-dist/tex/{name}.sty",),
                    f"name {name}\nrevision 1\n", tuple(executes),
                )

            calls: list[list[str]] = []

            def fake_tool(view_root, command, description, reporter):
                calls.append([Path(command[0]).name, *command[1:3]])
                if "_updmap" in command:
                    Path(command[-1]).write_text(
                        f"# Generated by {view_root}/bin/tlmgr on Tue Dec 22 2026\nMap newtx.map\n"
                    )

            with redirect_stdout(io.StringIO()), patch("texmini.view._run_view_tool", side_effect=fake_tool):
                plain = self._compose(base, root, record, [entry("plain", [])])
                self.assertEqual(calls, [])
                self.assertFalse(plain.regenerated)
                mapped = self._compose(base, root, record, [entry("fonty", ["addMap fonty.map"])])
            self.assertTrue(mapped.regenerated)
            tools = [call[1:3] for call in calls]
            self.assertIn(["generate", "_updmap"], tools)
            self.assertIn(["--nohash"], [call[1:2] for call in calls])
            self.assertTrue(any(call[0].startswith("updmap-sys") for call in calls))
            updmap = (mapped.path / "texmf-dist" / "web2c" / "updmap.cfg").read_text()
            self.assertNotIn(str(base), updmap)
            self.assertTrue(updmap.startswith("# Generated by TeX Live tools for a texMini view\n"))
            self.assertFalse((mapped.path / "texmf-dist" / "web2c" / "updmap.cfg").is_symlink())
            # The pristine record was not touched by regeneration.
            self.assertEqual(
                (record.generated_root / "texmf-dist/web2c/updmap.cfg").read_text(), "Map lm.map\n"
            )
            calls.clear()
            with redirect_stdout(io.StringIO()), patch("texmini.view._run_view_tool", side_effect=fake_tool):
                self._compose(base, root, record, [entry("hyph", ["AddHyphen name=x file=x.tex"])])
            self.assertIn(["generate", "language"], [call[1:3] for call in calls])
            self.assertTrue(any(call[0].startswith("fmtutil-sys") for call in calls))


class ViewCacheTest(unittest.TestCase):
    """The writable TEXMFCACHE that luaotfload needs lives outside the view."""

    _baseline = ViewCompositionTest._baseline
    _compose = ViewCompositionTest._compose

    def _published(self, base: Path):
        root, record = self._baseline(base)
        view.ensure_state_dir_writable(root.parent, root)
        with redirect_stdout(io.StringIO()):
            built = self._compose(base, root, record, link_mode="symlink")
        return root, record, built

    def test_locked_view_env_creates_marked_cache_outside_the_view(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root, record, built = self._published(Path(directory))
            before = _view_fingerprint(built.path)
            with patch.dict(os.environ, {"TEXMFVAR": "/host/var", "XDG_CONFIG_HOME": "/host/xdg"}):
                env = view.view_env(built.path)
            cache = root.parent / "caches" / built.path.name
            # luaotfload aborts with "no writeable cache path" unless the cache
            # exists and LuaTeX's openout_any=p allows writing there (TEXMFVAR).
            self.assertTrue(cache.is_dir())
            self.assertTrue(os.access(cache, os.W_OK))
            self.assertEqual(env["TEXMFCACHE"], cache.as_posix())
            self.assertEqual(env["TEXMFVAR"], cache.as_posix())
            self.assertEqual(env["VARTEXFONTS"], (cache / "fonts").as_posix())
            self.assertTrue((cache / "fonts").is_dir())
            # The writable cache is never searched: TEXMF names only view trees.
            self.assertEqual(env["TEXMF"], view.VIEW_TEXMF)
            self.assertNotIn("TEXMFVAR", env["TEXMF"])
            self.assertIn(f"TEXMF = {view.VIEW_TEXMF}\n", (built.path / "web2c/texmf.cnf").read_text())
            # Host luaotfload configuration is replaced by texMini's (texmf fonts only).
            self.assertEqual(env["XDG_CONFIG_HOME"], (cache / view.VIEW_XDG_CONFIG).as_posix())
            conf = cache / view.VIEW_XDG_CONFIG / "luaotfload" / "luaotfload.conf"
            self.assertIn("location-precedence = texmf", conf.read_text())
            # texMini owns it, and the content-addressed view is untouched.
            self.assertTrue(view._is_cache_directory(cache))
            self.assertFalse(str(cache).startswith(str(built.path)))
            self.assertEqual(_view_fingerprint(built.path), before)
            view.verify_view_sources(built, record)
            # Views still being composed and non-view directories get no cache.
            self.assertIsNone(view.ensure_view_cache(root.parent / "views" / ".tmp-x"))
            self.assertIsNone(view.ensure_view_cache(Path(directory) / "elsewhere"))

    def test_concurrent_builds_share_one_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _root, _record, built = self._published(Path(directory))
            barrier = threading.Barrier(8)

            def race(_):
                barrier.wait()
                return view.view_env(built.path)["TEXMFCACHE"]

            with ThreadPoolExecutor(8) as pool:
                caches = set(pool.map(race, range(8)))
            self.assertEqual(len(caches), 1)
            cache = Path(caches.pop())
            self.assertTrue(view._is_cache_directory(cache))
            leftovers = [p for p in cache.rglob(".tmp-*")]
            self.assertEqual(leftovers, [])

    def test_concurrent_builds_share_one_cache_under_windows_replace_semantics(self) -> None:
        # Windows CI regression: os.replace onto a file another thread has open
        # (or is replacing) raises PermissionError there. That transient race
        # must not divert a build to the private temp-dir fallback cache.
        real_replace = os.replace
        lock = threading.Lock()

        def windows_replace(source, destination):
            with lock:
                if os.path.exists(destination):
                    raise PermissionError(13, "Access is denied", os.fspath(destination))
                real_replace(source, destination)

        def no_fallback():
            raise AssertionError("a transient race must not fall back to the private cache")

        with tempfile.TemporaryDirectory() as directory:
            _root, _record, built = self._published(Path(directory))
            barrier = threading.Barrier(8)

            def race(_):
                barrier.wait()
                return view.view_env(built.path)["TEXMFCACHE"]

            with patch.object(view.os, "replace", windows_replace), patch.object(
                view, "_private_temporary_base", no_fallback
            ):
                with ThreadPoolExecutor(8) as pool:
                    caches = set(pool.map(race, range(8)))
                self.assertEqual(len(caches), 1)
                # Later builds find the valid marker and never replace it.
                self.assertEqual(view.view_env(built.path)["TEXMFCACHE"], next(iter(caches)))
            cache = Path(caches.pop())
            self.assertEqual(cache, view._state_view_cache(built.path))
            self.assertTrue(view._is_cache_directory(cache))
            self.assertEqual(list(cache.rglob(".tmp-*")), [])

    def test_small_file_publish_retries_transient_failures_and_raises_persistent_ones(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "luaotfload.conf"
            target.write_text("old\n", encoding="utf-8")
            real_replace = os.replace
            failures = iter([PermissionError(13, "Access is denied")] * 2)

            def flaky_replace(source, destination):
                failure = next(failures, None)
                if failure is not None:
                    raise failure
                real_replace(source, destination)

            with patch.object(view.os, "replace", flaky_replace), patch.object(view.time, "sleep"):
                view._write_if_changed(target, "new\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "new\n")

            def denied(_source, _destination):
                raise PermissionError(13, "Access is denied")

            with patch.object(view.os, "replace", denied), patch.object(view.time, "sleep"):
                with self.assertRaises(PermissionError):
                    view._write_if_changed(target, "newer\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "new\n")
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["luaotfload.conf"])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs POSIX permissions as non-root")
    def test_unwritable_shared_cache_falls_back_to_private_user_directory(self) -> None:
        # Container case: a persistent /var/lib/texmini whose caches/ was
        # created by another uid. The build must still get a writable cache.
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, _record, built = self._published(base)
            caches = root.parent / "caches"
            caches.mkdir()
            caches.chmod(0o555)
            temp = base / "tmp"
            temp.mkdir()
            with patch("texmini.view.tempfile.gettempdir", return_value=str(temp)):
                self._assert_private_fallback(caches, temp, built)

    def _assert_private_fallback(self, caches: Path, temp: Path, built) -> None:
        try:
            env = view.view_env(built.path)
            private = temp / f"texmini-{os.getuid()}"
            self.assertEqual(env["TEXMFCACHE"], (private / "caches" / built.path.name).as_posix())
            self.assertEqual(env["TEXMFVAR"], env["TEXMFCACHE"])
            self.assertEqual(private.stat().st_mode & 0o777, 0o700)
            self.assertTrue(view._is_cache_directory(Path(env["TEXMFCACHE"])))
            # A pre-created private directory others can write is refused.
            view.remove_tree(private)
            private.mkdir(mode=0o777)
            private.chmod(0o777)
            with self.assertRaisesRegex(model.TexMiniError, "TEXMINI_STATE_DIR"):
                view.view_env(built.path)
        finally:
            caches.chmod(0o755)

    def test_symlinked_caches_directory_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, _record, built = self._published(base)
            elsewhere = base / "elsewhere"
            elsewhere.mkdir()
            (root.parent / "caches").symlink_to(elsewhere, target_is_directory=True)
            temp = base / "tmp"
            temp.mkdir()
            with patch("texmini.view.tempfile.gettempdir", return_value=str(temp)):
                env = view.view_env(built.path)
            self.assertTrue(env["TEXMFCACHE"].startswith(temp.as_posix()))
            self.assertEqual(list(elsewhere.iterdir()), [])

    def test_prune_and_clean_remove_only_marked_caches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root, _record, built = self._published(Path(directory))
            state = root.parent
            view.view_env(built.path)
            cache = state / "caches" / built.path.name
            orphan = state / "caches" / ("f" * 32 + "-" + "a" * 12)
            orphan.mkdir()
            (orphan / view.CACHE_MARKER).write_text(json.dumps({"cache_schema": 1}))
            foreign = state / "caches" / "not-ours"
            foreign.mkdir()
            (foreign / "keep.txt").write_text("x")
            counts = view.prune_cache([state], older_than_days=30)
            self.assertEqual(counts["runtime_caches"], 1)
            self.assertFalse(orphan.exists())
            self.assertTrue(cache.is_dir(), "a cache whose view is still in use is kept")
            self.assertTrue((foreign / "keep.txt").exists())
            counts = view.clean_cache([state])
            self.assertEqual(counts["runtime_caches"], 1)
            self.assertFalse(cache.exists())
            self.assertTrue((foreign / "keep.txt").exists())


class StoreTest(unittest.TestCase):
    def _package(self, name, container, files, relocated=True):
        stanza = (
            f"name {name}\nrevision 3\nrelocated 1\ncontainerchecksum "
            f"{hashlib.sha512(container).hexdigest()}\nrunfiles size=1\n"
            + "".join(f" RELOC/{rel}\n" for rel in files)
        )
        return view.parse_tlpdb(stanza)[name]

    def _serve(self, base: Path, name: str, container: bytes):
        archive = base / "mirror" / "tlnet" / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        (archive / f"{name}.tar.xz").write_bytes(container)
        return _offline_tlnet(base / "mirror")

    def test_parse_tlpdb_relocation_binfiles_and_executes(self) -> None:
        packages = view.parse_tlpdb(
            "name newtx\nrevision 9\nrelocated 1\ncontainerchecksum ABC\n"
            "execute addMap newtx.map\ndepend kastrup\nrunfiles size=1\n"
            " RELOC/tex/latex/newtx/newtx.sty\ndocfiles size=1\n RELOC/doc/x.pdf details=\"x\"\n\n"
            "name biber.universal-darwin\nrevision 4\nbinfiles arch=universal-darwin size=1\n"
            " bin/universal-darwin/biber\n"
        )
        newtx = packages["newtx"]
        self.assertEqual(newtx.files, ("texmf-dist/tex/latex/newtx/newtx.sty",))
        self.assertEqual(newtx.executes, ("addMap newtx.map",))
        self.assertEqual(newtx.container_sha512, "abc")
        self.assertNotIn("RELOC/", newtx.installed_stanza())
        self.assertNotIn("relocated 1", newtx.installed_stanza())
        self.assertEqual(packages["biber.universal-darwin"].files, ("bin/universal-darwin/biber",))

    def test_store_entry_verifies_sha512_layout_and_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            container = _container("synthpkg", {SYNTH_STY: b"% s\n"})
            package = self._package("synthpkg", container, [SYNTH_STY])
            with self._serve(base, "synthpkg", container) as server, patch.dict(
                os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}
            ):
                entry = view.ensure_store_entry(base / "state", server.url, package)
                self.assertEqual(entry.files, (f"texmf-dist/{SYNTH_STY}",))
                stored = entry.path / "texmf-dist" / SYNTH_STY
                self.assertEqual(stored.read_bytes(), b"% s\n")
                self.assertFalse(os.access(stored, os.W_OK))
                # Reuse without downloading again.
                count = len(server.requests)
                view.ensure_store_entry(base / "state", server.url, package)
                self.assertEqual(len(server.requests), count)

                tampered = self._package("synthpkg", container + b"x", [SYNTH_STY])
                tampered = view.TlpdbPackage(**{**tampered.__dict__, "revision": 4})
                with self.assertRaisesRegex(model.TexMiniError, "SHA-512"):
                    view.ensure_store_entry(base / "state", server.url, tampered)

            wrong = self._package("other", _container("other", {"tex/a.sty": b"a"}), ["tex/b.sty"])
            with self._serve(base, "other", _container("other", {"tex/a.sty": b"a"})) as server, patch.dict(
                os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}
            ):
                with self.assertRaisesRegex(model.TexMiniError, "does not match the snapshot"):
                    view.ensure_store_entry(base / "state", server.url, wrong)

            payload = io.BytesIO()
            with tarfile.open(fileobj=payload, mode="w:xz") as archive:
                info = tarfile.TarInfo("../escape.sty")
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            evil = payload.getvalue()
            with self._serve(base, "evil", evil) as server, patch.dict(
                os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}
            ):
                with self.assertRaisesRegex(model.TexMiniError, "Unsafe path"):
                    view.ensure_store_entry(
                        base / "state", server.url, self._package("evil", evil, ["escape.sty"])
                    )
            self.assertFalse((base / "escape.sty").exists())
            leftovers = [p.name for p in (base / "state" / "store").iterdir() if p.name.startswith(".tmp-")]
            self.assertEqual(leftovers, [])

    def test_revision_drift_against_snapshot_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            record = view.load_baseline(root, root.parent, "darwin")
            sha = _write_fake_snapshot(base / "mirror" / "tlnet", {"synthpkg": (8, {SYNTH_STY: b"x"})})
            with _offline_tlnet(base / "mirror") as server, patch.dict(
                os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}
            ):
                with self.assertRaisesRegex(
                    model.TexMiniError, r"synthpkg \(expected r7, snapshot provides r8\)"
                ):
                    view.resolve_locked_packages(
                        record, _lock([("synthpkg", 7)], server.url, sha), root.parent,
                        server.url, auto_install=True, reporter=reporting.Reporter(),
                    )


class CacheLifecycleTest(unittest.TestCase):
    def test_prune_and_clean_delete_only_texmini_owned_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            record = view.load_baseline(root, root.parent, "darwin")
            state = root.parent
            view.ensure_state_dir_writable(state, root)
            with redirect_stdout(io.StringIO()):
                old = view.ensure_view(
                    root, state, record, (), snapshot_id="tl-2026.08", engine="pdflatex",
                    reporter=reporting.Reporter(),
                )
                fresh = view.ensure_view(
                    root, state, record, (), snapshot_id="tl-2026.08", engine="lualatex",
                    reporter=reporting.Reporter(),
                )
            orphan = state / "store" / "orphan-r1-abc"
            orphan.mkdir(parents=True)
            (orphan / view.STORE_MARKER).write_text(json.dumps({"schema_version": 1}))
            precious = state / "store" / "my-project"
            precious.mkdir()
            (precious / "thesis.tex").write_text("precious")
            unmarked_view = state / "views" / "not-a-view"
            unmarked_view.mkdir()
            (state / "store" / "dangling").symlink_to(base / "does-not-exist")
            stale_tmp = state / "views" / ".tmp-crashed"
            stale_tmp.mkdir()
            reconstructed = state / "baseline" / "darwin"
            reconstructed.mkdir(parents=True)
            (reconstructed / "baseline.json").write_text("{}")
            (state / "tlpdb").mkdir()
            cached_db = state / "tlpdb" / f"{'a' * 64}-texlive.tlpdb.xz"
            cached_db.write_bytes(b"db")
            long_ago = time.time() - 90 * 86400
            for path in (old.path.parent / f"{old.path.name}.last-used", orphan, precious, stale_tmp):
                os.utime(path, (long_ago, long_ago))
            before = _tree_digest(root)
            counts = view.prune_cache([state], 30)
            self.assertEqual(counts, {"views": 1, "store": 1, "temporary": 1, "cache": 0, "runtime_caches": 0, "skipped": 0})
            self.assertFalse(old.path.exists())
            self.assertTrue(fresh.path.exists())
            self.assertTrue((precious / "thesis.tex").is_file())
            self.assertTrue(unmarked_view.is_dir())
            out = io.StringIO()
            with patch.dict(os.environ, {"TEXMINI_STATE_DIR": str(state)}), redirect_stdout(out):
                self.assertEqual(cli.main(["cache", "info"]), 0)
                self.assertIn("locked views: 1", out.getvalue())
                self.assertIn("view runtime caches: 0", out.getvalue())
                self.assertEqual(cli.main(["cache", "clean"]), 0)
            self.assertFalse(fresh.path.exists())
            self.assertFalse(cached_db.exists())
            self.assertTrue((precious / "thesis.tex").is_file())
            self.assertTrue(unmarked_view.is_dir())
            self.assertTrue((reconstructed / "baseline.json").is_file())
            self.assertEqual(_tree_digest(root), before)
            self.assertTrue((root / view.BASELINE_DIR_NAME / "baseline.json").is_file())

    def test_unrelated_and_symlinked_directories_are_never_touched(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            # An unrelated directory (e.g. TEXMINI_STATE_DIR=$HOME) with texMini-like names.
            home = base / "home"
            (home / "store" / "my-project").mkdir(parents=True)
            (home / "store" / "my-project" / "thesis.tex").write_text("precious")
            (home / "baseline" / "darwin").mkdir(parents=True)
            (home / "baseline" / "darwin" / "baseline.json").write_text("{}")
            (home / "notes.txt").write_text("mine")
            old = time.time() - 90 * 86400
            os.utime(home / "store" / "my-project", (old, old))
            with patch.dict(os.environ, {"TEXMINI_STATE_DIR": str(home)}):
                states = view.cache_state_dirs()
                self.assertEqual(view.prune_cache(states, 0)["skipped"], 1)
                self.assertEqual(view.clean_cache(states)["skipped"], 1)
                errors = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(errors):
                    self.assertEqual(cli.main(["cache", "clean"]), 0)
                self.assertIn("Skipped 1", errors.getvalue())
            self.assertTrue((home / "store" / "my-project" / "thesis.tex").is_file())
            self.assertTrue((home / "baseline" / "darwin" / "baseline.json").is_file())
            with self.assertRaisesRegex(model.TexMiniError, "not created by texMini.*TEXMINI_STATE_DIR"):
                view.ensure_state_dir_writable(home)
            self.assertFalse((home / view.STATE_SENTINEL).exists())

            # A texMini state dir whose store/ and views/ are symlinks elsewhere.
            state = base / "state"
            view.ensure_state_dir_writable(state)
            elsewhere = base / "elsewhere"
            entry = elsewhere / "victim-r1-abc"
            entry.mkdir(parents=True)
            (entry / view.STORE_MARKER).write_text(json.dumps({"schema_version": 1}))
            os.utime(entry, (old, old))
            (state / "store").symlink_to(elsewhere, target_is_directory=True)
            (state / "views").symlink_to(elsewhere, target_is_directory=True)
            view.prune_cache([state], 0)
            view.clean_cache([state])
            self.assertTrue(entry.is_dir())
            self.assertTrue((state / "store").is_symlink())

    def test_state_dir_adoption_rules(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            existing = base / "runtimes" / "tl-2026.08"
            (existing / "TinyTeX").mkdir(parents=True)
            (existing / "package-map.json").write_text("{}")
            view.ensure_state_dir_writable(existing)  # the default layout is adopted
            self.assertTrue((existing / view.STATE_SENTINEL).is_file())
            custom = base / "opt"
            (custom / "tt").mkdir(parents=True)
            view.ensure_state_dir_writable(custom, custom / "tt")
            self.assertTrue(view.is_texmini_state_dir(custom))

    def test_cache_cli_rejects_bad_arguments(self) -> None:
        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["cache", "prune", "--days", "soon"]), 1)
            self.assertEqual(cli.main(["cache", "explode"]), 1)
        self.assertIn("--days", errors.getvalue())

    def test_cache_prune_and_clean_report_view_runtime_caches(self) -> None:
        counts = {"views": 1, "store": 2, "temporary": 3, "cache": 4, "runtime_caches": 5, "skipped": 0}
        out = io.StringIO()
        with patch("texmini.view.cache_state_dirs", return_value=[]), \
                patch("texmini.view.prune_cache", return_value=counts), \
                patch("texmini.view.clean_cache", return_value=counts), \
                redirect_stdout(out):
            self.assertEqual(cli.main(["cache", "prune"]), 0)
            self.assertEqual(cli.main(["cache", "clean"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertIn("5 view runtime caches", line)


class SubcommandDispatchTest(unittest.TestCase):
    def test_subcommands_only_from_first_argument(self) -> None:
        with patch("texmini.cli.run_tinytex_backend") as backend, patch(
            "texmini.cli._cache_command", return_value=0
        ) as cache:
            self.assertEqual(cli.main(["cache", "info"]), 0)
            self.assertEqual(cli.main(["--verbose", "cache", "info"]), 0)
            cache.assert_called_with(["info"], True)
            backend.assert_not_called()
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("cache.tex").write_text("\\documentclass{article}\n", encoding="utf-8")
                Path("paper.tex").write_text("\\documentclass{article}\n", encoding="utf-8")
                outcome = model.BuildOutcome(0, 0.1, True, layout=build.default_build_layout("cache.tex"))
                for argv, expected in ((["cache.tex"], "cache.tex"), (["paper.tex", "cache"], "paper.tex")):
                    with (
                        patch("texmini.cli.run_tinytex_backend", return_value=outcome) as backend,
                        patch("texmini.cli._cache_command") as cache,
                        redirect_stdout(io.StringIO()),
                    ):
                        cli.main(argv)
                    cache.assert_not_called()
                    self.assertEqual(backend.call_args.args[3], expected)
            finally:
                os.chdir(previous)


class LockCollectionTest(unittest.TestCase):
    def test_lock_always_recompiles_so_stale_view_recorder_output_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            paper = _Project(base, "paper", "")
            # Recorder output left by an earlier build in an isolated view.
            (paper.dir / "main.fls").write_text(
                f"PWD {paper.dir}\nINPUT {base}/views/x/texmf-dist/tex/latex/geometry/geometry.sty\n",
                encoding="utf-8",
            )
            forced: list[bool] = []

            def fake_compile(_engine, _args, _root, force=False, **_kwargs):
                forced.append(force)
                (paper.dir / "main.pdf").write_bytes(b"%PDF-1.5\n")
                (paper.dir / "main.log").write_text("ok\n", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="")

            previous = Path.cwd()
            try:
                os.chdir(paper.dir)
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    patch("texmini.build.missing_tinytex_source_files", return_value=[]),
                    patch(
                        "texmini.build.resolve_build_layout",
                        return_value=build.default_build_layout("main.tex"),
                    ),
                    patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                    redirect_stdout(io.StringIO()),
                ):
                    outcome = build.run_tinytex_backend(
                        "pdflatex", True, False, "main.tex", ["main.tex"], lock=True
                    )
            finally:
                os.chdir(previous)
            self.assertEqual(outcome.returncode, 0)
            self.assertEqual(forced, [True])

    def test_fdb_latexmk_inputs_add_tool_only_packages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(
                root,
                packages={
                    "geometry": (54080, ["texmf-dist/tex/latex/geometry/geometry.sty"]),
                    "apalike-only": (5, ["texmf-dist/bibtex/bst/apalike-only/apalikeonly.bst"]),
                },
            )
            project = base / "paper"
            project.mkdir()
            source = project / "main.tex"
            source.write_text("x", encoding="utf-8")
            (project / "main.fls").write_text(
                f"PWD {project}\nINPUT {root / 'texmf-dist/tex/latex/geometry/geometry.sty'}\n",
                encoding="utf-8",
            )
            layout = BuildLayout(source, "main", project, project, project / "main.pdf", project / "main.log")
            requirements = model.SourceRequirements((), (), ())
            without = lockfile.collect_project_packages(root, layout, "pdflatex", requirements, ())
            self.assertEqual([p.name for p in without], ["geometry"])
            bst = root / "texmf-dist/bibtex/bst/apalike-only/apalikeonly.bst"
            (project / "main.fdb_latexmk").write_text(
                "# Fdb version 4\n"
                '["bibtex main"] 1 "main.aux" "main.bbl" "main" 1 0\n'
                f'  "{bst}" 1 10 abc ""\n'
                '  "main.aux" 1 10 abc "pdflatex"\n'
                "  (generated)\n"
                f'  "{root / "texmf-dist/tex/latex/geometry/never-read.sty"}"\n',
                encoding="utf-8",
            )
            with_fdb = lockfile.collect_project_packages(root, layout, "pdflatex", requirements, ())
            self.assertEqual(
                [(p.name, p.revision) for p in with_fdb], [("apalike-only", 5), ("geometry", 54080)]
            )


if __name__ == "__main__":
    unittest.main()


def _tar(members) -> bytes:
    """Build a tar.xz from (name, kind, payload) tuples; kind is file/symlink/hardlink/fifo/dir."""
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:xz") as archive:
        for name, kind, data in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
                continue
            info.type = {
                "symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE,
                "fifo": tarfile.FIFOTYPE, "dir": tarfile.DIRTYPE, "device": tarfile.CHRTYPE,
            }[kind]
            if kind in {"symlink", "hardlink"}:
                info.linkname = data
            archive.addfile(info)
    return payload.getvalue()


class HardeningTest(unittest.TestCase):
    def _fetch(self, base: Path, name: str, container: bytes, files, relocated=False):
        stanza = (
            f"name {name}\nrevision 1\n" + ("relocated 1\n" if relocated else "")
            + f"containerchecksum {hashlib.sha512(container).hexdigest()}\n"
            + f"runfiles size={len(files)}\n" + "".join(f" {rel}\n" for rel in files)
        )
        package = view.parse_tlpdb(stanza)[name]
        archive = base / "mirror" / "tlnet" / "archive"
        archive.mkdir(parents=True, exist_ok=True)
        (archive / f"{name}.tar.xz").write_bytes(container)
        with _offline_tlnet(base / "mirror") as server, patch.dict(
            os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}
        ):
            return view.ensure_store_entry(base / "state", server.url, package)

    def test_container_extraction_never_escapes_or_writes_through_links(self) -> None:
        cases = {
            "chained symlinks": [
                ("d/s", "symlink", ".."), ("d/l", "symlink", "s/../.."),
                ("d/l/ESCAPED.txt", "file", b"pwned"),
            ],
            "chained link resolving outside": [
                ("d/s", "symlink", ".."), ("d/l", "symlink", "s/../../.."),
            ],
            "duplicate file then link": [
                ("a/x.sty", "file", b"ok"), ("a/x.sty", "symlink", "../../ESCAPED.txt"),
            ],
            "duplicate link then file": [
                ("a/x.sty", "symlink", "../../ESCAPED.txt"), ("a/x.sty", "file", b"pwned"),
            ],
            "file below a link member": [
                ("a", "symlink", "."), ("a/ESCAPED.txt", "file", b"pwned"),
            ],
            "hard link member": [("a/x.sty", "file", b"ok"), ("a/y.sty", "hardlink", "a/x.sty")],
            "fifo member": [("a/pipe", "fifo", None)],
            "device member": [("a/dev", "device", None)],
            "absolute link": [("a/x", "symlink", "/etc/passwd")],
            # Case-insensitive file systems (NTFS, APFS) treat "A" as the link "a".
            "file below a case-variant link": [
                ("a", "symlink", "."), ("A/ESCAPED.txt", "file", b"pwned"),
            ],
            "link below a case-variant link": [
                ("a", "symlink", ".."), ("A/l", "symlink", "ESCAPED.txt"),
            ],
            "chain through a case-variant link": [
                ("d", "symlink", ".."), ("l", "symlink", "D/ESCAPED.txt"),
            ],
            "chain through an 8.3 short name": [
                ("verylongname", "symlink", ".."), ("l", "symlink", "VERYLO~1/ESCAPED.txt"),
            ],
            "link loop": [("a", "symlink", "b"), ("b", "symlink", "a")],
        }
        for label, members in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                files = sorted({name for name, kind, _ in members if kind in {"file", "symlink"}})
                with self.assertRaisesRegex(model.TexMiniError, "integrity checks"):
                    self._fetch(base, "evil", _tar(members), files)
                self.assertEqual(list(base.rglob("ESCAPED.txt")), [])
                leftovers = [p.name for p in (base / "state" / "store").iterdir()]
                self.assertEqual(leftovers, [], "nothing may be published or left behind")

    def test_safe_internal_links_are_kept(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            entry = self._fetch(
                base, "tool.universal-darwin",
                _tar([
                    ("bin/universal-darwin/tool", "symlink",
                     "../../texmf-dist/scripts/tool/tool.pl"),
                    ("bin/universal-darwin/alias", "symlink", "tool"),
                ]),
                ["bin/universal-darwin/alias", "bin/universal-darwin/tool"],
            )
            self.assertTrue((entry.path / "bin/universal-darwin/tool").is_symlink())

    _SAFE_LINKS = [
        ("bin/universal-darwin/tool", "symlink", "../../texmf-dist/scripts/tool/tool.pl"),
        ("bin/universal-darwin/alias", "symlink", "tool"),
    ]

    # A POSIX simulation of Windows 8.3 short-name aliasing. On Windows itself the
    # runner's temp directory already has that aliasing, and
    # test_safe_internal_links_are_kept exercises the real behaviour.
    @unittest.skipIf(os.name == "nt", "simulates Windows path aliasing on POSIX")
    def test_safe_internal_links_are_kept_under_windows_realpath(self) -> None:
        # Windows CI regression. The runner's temp dir is spelled with an 8.3
        # short name (C:\Users\RUNNER~1\...). ntpath.realpath canonicalises an
        # existing path to its long name, but for a dangling link it only
        # joins the link text onto the path as given, keeping RUNNER~1. Here
        # the state dir is reached through an alias symlink (the "short name")
        # and realpath is replaced by that non-strict Windows algorithm.
        real_realpath = os.path.realpath

        def windows_realpath(path, *args, **kwargs):
            path = os.path.abspath(os.fspath(path))
            if os.path.exists(path):
                return real_realpath(path)  # _getfinalpathname succeeds: long name
            seen = set()
            while os.path.islink(path) and path not in seen:  # ntpath._readlink_deep
                seen.add(path)
                path = os.path.normpath(os.path.join(os.path.dirname(path), os.readlink(path)))
            return path

        with tempfile.TemporaryDirectory() as directory:
            long_name = Path(real_realpath(directory)) / "runneradmin"
            long_name.mkdir()
            short_name = Path(directory) / "RUNNER~1"
            short_name.symlink_to(long_name, target_is_directory=True)
            with patch.object(view.os.path, "realpath", windows_realpath):
                entry = self._fetch(
                    short_name, "tool.universal-darwin", _tar(self._SAFE_LINKS),
                    ["bin/universal-darwin/alias", "bin/universal-darwin/tool"],
                )
            self.assertTrue((entry.path / "bin/universal-darwin/alias").is_symlink())

    def test_link_member_resolution_is_lexical_and_strict(self) -> None:
        links = {
            "bin/x86_64-linux/tool": "../../texmf-dist/scripts/tool/tool.pl",
            "bin/x86_64-linux/alias": "tool",
            "bin/x86_64-linux/again": "./alias",
            "texmf-dist/up": "..",
            "texmf-dist/via": "up/texmf-dist/scripts",
            "loop/a": "b",
            "loop/b": "a",
            "esc/a": "../../x",
            "esc/b": "../a/../../x",
            "Case/x": "../CASE/y",
            "Case/link": "..",
            "Case/case": "LINK/../..",
            "dots/a": "b./x",
            "short/a": "PROGRA~1/x",
        }
        resolve = view.resolve_member_link
        self.assertEqual(resolve("bin/x86_64-linux/tool", links), "texmf-dist/scripts/tool/tool.pl")
        self.assertEqual(resolve("bin/x86_64-linux/alias", links), "texmf-dist/scripts/tool/tool.pl")
        self.assertEqual(resolve("bin/x86_64-linux/again", links), "texmf-dist/scripts/tool/tool.pl")
        self.assertEqual(resolve("texmf-dist/up", links), "")
        self.assertEqual(resolve("texmf-dist/via", links), "texmf-dist/scripts")
        # A directory that is not a link may differ in case: no link is reached.
        self.assertEqual(resolve("Case/x", links), "CASE/y")
        for escaping in ("loop/a", "esc/a", "esc/b", "Case/case", "dots/a", "short/a"):
            with self.subTest(escaping):
                self.assertIsNone(resolve(escaping, links))

    def test_link_targets_use_native_separators_and_kinds(self) -> None:
        calls = []
        real_symlink = os.symlink

        def recording_symlink(source, target, target_is_directory=False, **kwargs):
            calls.append((os.path.basename(target), source, target_is_directory))
            real_symlink(source, target, target_is_directory, **kwargs)

        with tempfile.TemporaryDirectory() as directory, patch.object(
            view.os, "symlink", recording_symlink
        ):
            self._fetch(
                Path(directory), "pkg",
                _tar([
                    ("texmf-dist/scripts/pkg/run.pl", "file", b"1"),
                    ("texmf-dist/link-dir", "symlink", "scripts/pkg"),
                    ("texmf-dist/link-file", "symlink", "scripts/pkg/run.pl"),
                ]),
                ["texmf-dist/link-dir", "texmf-dist/link-file", "texmf-dist/scripts/pkg/run.pl"],
            )
        self.assertEqual(sorted(calls), [
            ("link-dir", os.path.join("scripts", "pkg"), True),
            ("link-file", os.path.join("scripts", "pkg", "run.pl"), False),
        ])

    def test_symlink_privilege_error_is_reported_cleanly(self) -> None:
        def no_privilege(*_args, **_kwargs):
            error = OSError(22, "A required privilege is not held by the client")
            error.winerror = 1314  # ERROR_PRIVILEGE_NOT_HELD, as on Windows without it
            raise error

        with tempfile.TemporaryDirectory() as directory, patch.object(
            view.os, "symlink", no_privilege
        ):
            base = Path(directory)
            with self.assertRaisesRegex(model.TexMiniError, "Developer Mode"):
                self._fetch(
                    base, "tool.universal-darwin", _tar(self._SAFE_LINKS),
                    ["bin/universal-darwin/alias", "bin/universal-darwin/tool"],
                )
            self.assertEqual(list((base / "state" / "store").iterdir()), [])

    def test_environment_scrub_covers_suffixed_lowercase_and_cnf_variables(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            view_root = Path(directory)
            (view_root / "texmf-dist" / "web2c").mkdir(parents=True)
            (view_root / "texmf-dist" / "web2c" / "texmf.cnf").write_text(
                "% comment = ignored\nmy_custom_limit = 5\nFOOINPUTS.pdftex = x\n"
            )
            host = {
                name: "x"
                for name in (
                    "TEXINPUTS", "TEXINPUTS.pdflatex", "TEXINPUTS_pdflatex", "shell_escape",
                    "shell_escape.pdflatex", "shell_escape_pdflatex", "shell_escape_commands",
                    "openin_any", "openout_any", "WEB2C", "MKTEXFMT", "TEXMFDOTDIR",
                    "file_line_error_style", "my_custom_limit", "my_custom_limit.pdftex",
                    "FOOINPUTS", "TEXFONTMAPS",
                )
            }
            keep = {"PATH": "/usr/bin", "HOME": "/home/me", "LANG": "C", "LATEXMKRCSYS": "/rc"}
            env = view.view_env(view_root, {**host, **keep})
            self.assertEqual(sorted(set(host) & set(env)), [])
            for name, value in keep.items():
                self.assertEqual(env[name], value)
            self.assertIn("TEXMFCNF", env)
            reproducible = build.apply_reproducible_env(
                {"shell_escape": "t", "shell_escape_pdflatex": "t", "PATH": "/usr/bin"},
                Path(directory) / "main.tex",
            )
            self.assertNotIn("shell_escape", reproducible)
            self.assertNotIn("shell_escape_pdflatex", reproducible)

    def test_locked_builds_skip_user_latexmkrc_but_keep_project_rc(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            paper = _Project(base, "paper", "")
            (paper.dir / "latexmkrc").write_text("$pdf_mode = 1;\n")
            lockfile.write_lockfile(paper.dir / "texmini.lock", _lock([("geometry", 54080)]))
            calls: list[list[str]] = []
            previous = Path.cwd()
            try:
                os.chdir(paper.dir)

                def fake_compile(_engine, args, _root, **_kwargs):
                    calls.append(list(args))
                    (paper.dir / "main.pdf").write_bytes(b"%PDF")
                    (paper.dir / "main.log").write_text("ok\n")
                    return SimpleNamespace(returncode=0, stdout="")

                for locked in (True, False):
                    with (
                        patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                        patch("texmini.build.missing_tinytex_source_files", return_value=[]),
                        patch("texmini.build.ensure_tinytex_engine"),
                        patch(
                            "texmini.build.resolve_build_layout",
                            return_value=build.default_build_layout("main.tex"),
                        ),
                        patch("texmini.build.runtime_supports_layout_hook", return_value=False),
                        patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                        redirect_stdout(io.StringIO()),
                    ):
                        outcome = build.run_tinytex_backend(
                            "pdflatex", True, False, "main.tex", ["main.tex"], locked=locked
                        )
                    self.assertEqual(outcome.returncode, 0)
            finally:
                os.chdir(previous)
            locked_args, unlocked_args = calls
            rc = str(Path(build.__file__).with_name("texmini_latexmkrc"))
            self.assertEqual(locked_args[:4], ["-norc", "-r", rc, "-r"])
            self.assertTrue(Path(locked_args[4]).samefile(paper.dir / "latexmkrc"))
            self.assertEqual(locked_args[-1], "main.tex")
            self.assertNotIn("-norc", unlocked_args)
            # Without a shell-escape lock, texMini pins restricted shell escape.
            self.assertIn(build.RESTRICTED_SHELL_ESCAPE_ARG, locked_args)
            self.assertNotIn(build.RESTRICTED_SHELL_ESCAPE_ARG, unlocked_args)

    def test_engine_reported_shell_escape_mode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "paper.log"
            for status, expected in (
                (" \\write18 enabled.", "unrestricted"),
                (" restricted \\write18 enabled.", "restricted"),
                (" \\write18 disabled.", "disabled"),
                (" system commands enabled.", "unrestricted"),
                (" restricted system commands enabled.", "restricted"),
            ):
                log.write_text(f"This is pdfTeX\n{status}\n**paper.tex\n \\write18 enabled.\n")
                self.assertEqual(build.engine_shell_escape_mode(log), expected)
            # Only the header before the first ** line counts (document text can't spoof it).
            log.write_text("This is pdfTeX\n restricted \\write18 enabled.\n**paper.tex\n\\write18 enabled.\n")
            self.assertEqual(build.engine_shell_escape_mode(log), "restricted")
            log.write_text("This is pdfTeX\n**paper.tex\n \\write18 enabled.\n")
            self.assertIsNone(build.engine_shell_escape_mode(log))

    def test_luatex_trailer_id_is_path_independent(self) -> None:
        first = build.luatex_trailer_id("1767225600", "paper.tex")
        self.assertRegex(first, r"\A[0-9A-F]{32}\Z")
        self.assertEqual(first, build.luatex_trailer_id("1767225600", "paper.tex"))
        self.assertNotEqual(first, build.luatex_trailer_id("1767225601", "paper.tex"))
        rc = (Path(build.__file__).with_name("texmini_latexmkrc")).read_text()
        self.assertIn("\\pdfvariable trailerid", rc)
        self.assertIn(build.LUATEX_TRAILER_ID_ENV, rc)

    def test_locked_builds_reject_engine_command_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            paper = _Project(base, "paper", "")
            lockfile.write_lockfile(paper.dir / "texmini.lock", _lock([("geometry", 54080)]))
            previous = Path.cwd()
            try:
                os.chdir(paper.dir)
                for args in (
                    ["-latexoption=-shell-escape"],
                    ["-pdflatex=pdflatex -shell-escape %O %S"],
                    ["-e", "$pdflatex = 'pdflatex -shell-escape %O %S'"],
                    ["-r", "evil.rc"],
                    ["-usepretex=\\immediate\\write18{x}"],
                    ["--enable-write18"],
                    ["-pdflua"],
                ):
                    with self.subTest(args=args), \
                            patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}), \
                            patch("texmini.build.run_tinytex_compile") as compile_, \
                            redirect_stdout(io.StringIO()):
                        try:
                            outcome = build.run_tinytex_backend(
                                "pdflatex", True, False, "main.tex", [*args, "main.tex"],
                                locked=True,
                            )
                        except model.TexMiniError:
                            outcome = None
                        self.assertTrue(outcome is None or outcome.returncode != 0)
                        compile_.assert_not_called()
            finally:
                os.chdir(previous)

    def test_snapshot_drift_is_a_lock_drift_outcome(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            sha = _write_fake_snapshot(base / "mirror" / "tlnet", {"synthpkg": (8, {SYNTH_STY: b"x"})})
            paper = _Project(base, "paper", "\\usepackage{synthpkg}\n")
            with _offline_tlnet(base / "mirror") as server:
                with patch.dict(os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}):
                    lockfile.write_lockfile(
                        paper.dir / "texmini.lock",
                        _lock([("synthpkg", 7), ("missingpkg", 1)], server.url, sha),
                    )
                outcome, compiled = paper.build_locked(root)
            self.assertEqual(outcome.failure_kind, model.FailureKind.LOCK_DRIFT)
            self.assertEqual(compiled, [])
            self.assertIn("synthpkg (expected r7, snapshot provides r8)", outcome.primary_error.message)
            self.assertIn("missingpkg (not in snapshot", outcome.primary_error.message)

    def test_store_entries_are_matched_on_the_locks_sha512(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            record = view.load_baseline(root, root.parent, "darwin")
            state = base / "state"
            # Same name and revision from a different snapshot, different content.
            impostor = state / "store" / "synthpkg-r7-0000000000000000"
            (impostor / "texmf-dist" / "tex").mkdir(parents=True)
            (impostor / view.STORE_MARKER).write_text(json.dumps({
                "schema_version": 1, "name": "synthpkg", "revision": 7,
                "container_sha512": "0" * 128, "files": [], "stanza": "name synthpkg",
            }))
            sha = _write_fake_snapshot(base / "mirror" / "tlnet", {"synthpkg": (7, {SYNTH_STY: b"real"})})
            with _offline_tlnet(base / "mirror") as server, patch.dict(
                os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}
            ), redirect_stdout(io.StringIO()):
                resolution = view.resolve_locked_packages(
                    record, _lock([("synthpkg", 7)], server.url, sha), state, server.url,
                    auto_install=True, reporter=reporting.Reporter(),
                )
            (entry,) = resolution.entries
            self.assertNotEqual(entry.path, impostor)
            self.assertEqual((entry.path / "texmf-dist" / SYNTH_STY).read_bytes(), b"real")

    def test_real_concurrency_for_views_and_store_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, packages=BASE_PACKAGES)
            record = view.load_baseline(root, root.parent, "darwin")
            state = base / "state"
            container = _container("synthpkg", {SYNTH_STY: b"% s\n"})
            package = view.parse_tlpdb(
                "name synthpkg\nrevision 7\nrelocated 1\n"
                f"containerchecksum {hashlib.sha512(container).hexdigest()}\n"
                f"runfiles size=1\n RELOC/{SYNTH_STY}\n"
            )["synthpkg"]
            archive = base / "mirror" / "tlnet" / "archive"
            archive.mkdir(parents=True)
            (archive / "synthpkg.tar.xz").write_bytes(container)
            workers = 8
            barrier = threading.Barrier(workers)

            def race(_):
                barrier.wait()
                entry = view.ensure_store_entry(state, server.url, package)
                built = view.ensure_view(
                    root, state, record, (entry,), snapshot_id="tl-2026.08",
                    engine="pdflatex", reporter=reporting.Reporter(), link_mode="symlink",
                )
                return entry.path, built.path

            with _offline_tlnet(base / "mirror") as server, patch.dict(
                os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}
            ), redirect_stdout(io.StringIO()):
                with ThreadPoolExecutor(workers) as pool:
                    results = list(pool.map(race, range(workers)))
            self.assertEqual(len(set(results)), 1)
            entry_path, view_path = results[0]
            self.assertTrue((view_path / "texmf-dist" / SYNTH_STY).is_file())
            for directory_ in (state / "store", state / "views"):
                names = [p.name for p in directory_.iterdir()]
                self.assertEqual([n for n in names if n.startswith((".tmp-", ".trash-"))], [])
            self.assertEqual(len([p for p in (state / "store").iterdir()]), 1)
