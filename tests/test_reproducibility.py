from __future__ import annotations

import hashlib
import io
import json
import lzma
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.response import addinfourl

from scripts import sync_tlnet_snapshot
from texmini import __version__, _download, build, cli, fonts, lockfile, model, reporting, runtime, view

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def _offline_tlnet(directory: Path):
    mirror = SimpleNamespace(url="http://127.0.0.1/tlnet", requests=[])

    def open_file(request, timeout):
        assert request.full_url.startswith(mirror.url + "/")
        mirror.requests.append(request.selector)
        path = directory / request.selector.lstrip("/")
        return addinfourl(path.open("rb"), {}, request.full_url, 200)

    with patch("urllib.request.urlopen", side_effect=open_file):
        yield mirror


def _write_fake_managed_runtime(
    root: Path,
    *,
    snapshot_id: str = "tl-2026.08",
    repository: str = "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
    tlpdb_sha256: str | None = None,
    packages: dict[str, tuple[int, list[str]]] | None = None,
    extra_tools: tuple[str, ...] = (),
    baseline: bool = True,
) -> None:
    binary = root / "bin" / "test"
    binary.mkdir(parents=True, exist_ok=True)
    suffix = ".exe" if os.name == "nt" else ""
    for name in ("latexmk", "kpsewhich", "pdflatex", "lualatex", *extra_tools):
        tool = binary / f"{name}{suffix}"
        tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tool.chmod(0o755)
    tlmgr = binary / ("tlmgr.bat" if os.name == "nt" else "tlmgr")
    tlmgr.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    tlmgr.chmod(0o755)
    if os.name == "nt":
        runscript = root / "bin" / "windows" / "runscript.tlu"
        perl = root / "tlpkg" / "tlperl" / "bin" / "perl.exe"
        runscript.parent.mkdir(parents=True, exist_ok=True)
        perl.parent.mkdir(parents=True, exist_ok=True)
        runscript.write_text("", encoding="utf-8")
        perl.write_text("", encoding="utf-8")

    metadata = {
        "schema_version": 2,
        "texmini_version": __version__,
        "snapshot_id": snapshot_id,
        "tinytex_version": "2026.08",
        "platform": "darwin",
        "asset": "TinyTeX-1-darwin-v2026.08.tar.xz",
        "sha256": "a" * 64,
        "repository": repository,
        "tlpdb_sha256": tlpdb_sha256,
    }
    (root / runtime.RUNTIME_METADATA).write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
    )

    if packages is not None:
        tlpdb_file = root / "tlpkg" / "texlive.tlpdb"
        tlpdb_file.parent.mkdir(parents=True, exist_ok=True)
        tool_files = sorted(
            path.relative_to(root).as_posix() for path in binary.iterdir()
        )
        stanzas: list[str] = [
            "name 00texlive.config\ncategory TLCore\nrevision 70000\n",
            "name 00texlive.installation\ncategory TLCore\n",
            # The fake TeX tools are part of the fake TinyTeX baseline.
            "name zz-fake-tools\ncategory TLCore\nrevision 1\n"
            f"binfiles size={len(tool_files)}\n"
            + "".join(f" {rel}\n" for rel in tool_files),
        ]
        for pkg_name, (revision, runfiles) in sorted(packages.items()):
            lines = [f"name {pkg_name}", "category Package", f"revision {revision}"]
            if runfiles:
                lines.append(f"runfiles size={len(runfiles)}")
                for rel in runfiles:
                    lines.append(f" {rel}")
                    full = root / rel
                    full.parent.mkdir(parents=True, exist_ok=True)
                    full.write_text(f"% {pkg_name}\n", encoding="utf-8")
            stanzas.append("\n".join(lines) + "\n")
        tlpdb_file.write_text("\n".join(stanzas), encoding="utf-8")
        if baseline:
            # Mirror install_tinytex_runtime: record the pristine baseline that
            # isolated --locked views are composed from.
            view.capture_baseline(root, root / view.BASELINE_DIR_NAME, "darwin")


def _container(name: str, files: dict[str, bytes], relocated: bool = True) -> bytes:
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:xz") as archive:
        for rel, content in sorted(files.items()):
            info = tarfile.TarInfo(rel)
            info.size = len(content)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(content))
        tlpobj = f"name {name}\n".encode()
        info = tarfile.TarInfo(f"tlpkg/tlpobj/{name}.tlpobj")
        info.size = len(tlpobj)
        archive.addfile(info, io.BytesIO(tlpobj))
    return payload.getvalue()


def _write_fake_snapshot(
    tlnet: Path,
    packages: dict[str, tuple],
) -> str:
    """Write a loopback-served tlnet snapshot; return its pinned tlpdb SHA-256.

    Each package maps to ``(revision, {texmf-dist-relative path: bytes})`` and an
    optional tuple of execute directives.
    """
    (tlnet / "archive").mkdir(parents=True, exist_ok=True)
    (tlnet / "tlpkg").mkdir(parents=True, exist_ok=True)
    stanzas = ["name 00texlive.config\ncategory TLCore\nrevision 70000\n"]
    for name, spec in sorted(packages.items()):
        revision, files = spec[0], spec[1]
        executes = spec[2] if len(spec) > 2 else ()
        container = _container(name, files)
        (tlnet / "archive" / f"{name}.tar.xz").write_bytes(container)
        lines = [
            f"name {name}", "category Package", f"revision {revision}", "relocated 1",
            f"containersize {len(container)}",
            f"containerchecksum {hashlib.sha512(container).hexdigest()}",
            *(f"execute {execute}" for execute in executes),
            f"runfiles size={len(files)}",
            *(f" RELOC/{rel}" for rel in sorted(files)),
        ]
        stanzas.append("\n".join(lines) + "\n")
    compressed = lzma.compress("\n".join(stanzas).encode("utf-8"))
    (tlnet / "tlpkg" / "texlive.tlpdb.xz").write_bytes(compressed)
    return hashlib.sha256(compressed).hexdigest()


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            digest.update(f"L {rel} {os.readlink(path)}\n".encode())
        elif path.is_file():
            stat_result = path.stat()
            digest.update(f"F {rel} {stat_result.st_mtime_ns} ".encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        else:
            digest.update(f"D {rel}\n".encode())
    return digest.hexdigest()


class PinnedSnapshotMirrorTest(unittest.TestCase):
    def setUp(self) -> None:
        runtime.clear_verified_tlpdb_cache()

    def tearDown(self) -> None:
        runtime.clear_verified_tlpdb_cache()

    def test_v2_manifest_parsing_and_validation(self) -> None:
        base = {
            "schema_version": 2,
            "snapshot_id": "tl-2026.08",
            "tinytex_version": "2026.08",
            "repository": "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
            "tlpdb_sha256": "a" * 64,
            "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
            "asset_base_url": "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tinytex",
            "assets": {
                "darwin": {
                    "filename": "TinyTeX-1-darwin-v2026.08.tar.xz",
                    "sha256": "1" * 64,
                    "format": "tar.xz",
                },
                "linux-x86_64": {
                    "filename": "TinyTeX-1-linux-x86_64-v2026.08.tar.xz",
                    "sha256": "2" * 64,
                    "format": "tar.xz",
                },
                "linux-arm64": {
                    "filename": "TinyTeX-1-linux-arm64-v2026.08.tar.xz",
                    "sha256": "3" * 64,
                    "format": "tar.xz",
                },
                "linuxmusl-x86_64": {
                    "filename": "TinyTeX-1-linuxmusl-x86_64-v2026.08.tar.xz",
                    "sha256": "4" * 64,
                    "format": "tar.xz",
                },
                "windows-x86_64": {
                    "filename": "TinyTeX-1-windows-v2026.08.exe",
                    "sha256": "5" * 64,
                    "format": "windows-sfx",
                },
            },
        }
        parsed = runtime._parse_runtime_manifest(base)
        self.assertEqual(parsed.schema_version, 2)
        self.assertEqual(parsed.snapshot_id, "tl-2026.08")
        self.assertEqual(parsed.tlpdb_sha256, "a" * 64)
        self.assertEqual(
            runtime.tinytex_asset_urls(parsed, parsed.assets["darwin"]),
            (
                "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tinytex/"
                "TinyTeX-1-darwin-v2026.08.tar.xz",
                "https://github.com/rstudio/tinytex-releases/releases/download/"
                "v2026.08/TinyTeX-1-darwin-v2026.08.tar.xz",
            ),
        )

        bad_mutations = {
            "path traversal snapshot_id": lambda d: d.update({"snapshot_id": "../evil"}),
            "uppercase tlpdb_sha256": lambda d: d.update({"tlpdb_sha256": "A" * 64}),
            "invalid tlpdb_path": lambda d: d.update({"tlpdb_path": "archive/foo.tar.xz"}),
            "insecure asset_base_url": lambda d: d.update(
                {"asset_base_url": "http://tmnet.alexmiller.phd/tinytex"}
            ),
        }
        for label, mutate in bad_mutations.items():
            with self.subTest(label=label):
                data = json.loads(json.dumps(base))
                mutate(data)
                with self.assertRaisesRegex(
                    model.TexMiniError, "Invalid TinyTeX runtime manifest"
                ):
                    runtime._parse_runtime_manifest(data)

    def test_local_http_tlnet_mirror_verifies_tlpdb_and_rejects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mirror_dir = Path(directory) / "mirror"
            tlpdb_file = mirror_dir / "tlnet" / "tlpkg" / "texlive.tlpdb.xz"
            tlpdb_file.parent.mkdir(parents=True)
            payload = b"frozen-texlive-tlpdb-xz-bytes"
            tlpdb_file.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()

            root = Path(directory) / "runtime"
            _write_fake_managed_runtime(root, tlpdb_sha256=expected_sha)

            with _offline_tlnet(mirror_dir) as server:
                with patch.dict(
                    os.environ,
                    {
                        "TEXMINI_REPOSITORY": server.url,
                        "TEXMINI_ALLOW_LOCAL_HTTP": "1",
                    },
                ):
                    # Verified TLPDB passes and configures tlmgr to skip expiring GPG
                    # while enforcing SHA-256 in texmini._download.
                    with patch(
                        "texmini.runtime.run_command",
                        return_value=SimpleNamespace(returncode=0, stdout="ok"),
                    ) as run:
                        result = runtime.install_tinytex_packages(
                            root,
                            ["geometry"],
                            env={},
                            tlpdb_sha256=expected_sha,
                        )

                    self.assertEqual(result.returncode, 0)
                    self.assertIn("/tlnet/tlpkg/texlive.tlpdb.xz", server.requests)
                    cmd = run.call_args.args[0]
                    self.assertIn("--verify-repo=none", cmd)
                    self.assertIn(server.url, cmd)
                    tlmgr_env = run.call_args.kwargs["env"]
                    self.assertEqual(
                        tlmgr_env["TEXMINI_EXPECTED_TLPDB_SHA256"], expected_sha
                    )
                    self.assertEqual(
                        tlmgr_env["TEXMINI_EXPECTED_TLPDB_PATH"],
                        "tlpkg/texlive.tlpdb.xz",
                    )

                    # In-transit downloader enforcement catches tampering too.
                    out_file = Path(directory) / "downloaded.xz"
                    with patch.dict(
                        os.environ,
                        {
                            "TEXMINI_EXPECTED_TLPDB_SHA256": expected_sha,
                            "TEXMINI_EXPECTED_TLPDB_PATH": "tlpkg/texlive.tlpdb.xz",
                        },
                    ):
                        self.assertEqual(
                            _download.main(
                                [str(out_file), f"{server.url}/tlpkg/texlive.tlpdb.xz"]
                            ),
                            0,
                        )

                    # Tamper with 1 byte on the mirror and clear process cache.
                    tlpdb_file.write_bytes(payload + b"!")
                    runtime.clear_verified_tlpdb_cache()
                    with (
                        patch("texmini.runtime.run_command") as run_after_tamper,
                        self.assertRaisesRegex(
                            model.TexMiniError,
                            "Repository package database integrity check failed",
                        ),
                    ):
                        runtime.install_tinytex_packages(
                            root,
                            ["geometry"],
                            env={},
                            tlpdb_sha256=expected_sha,
                        )
                    run_after_tamper.assert_not_called()

                    # Downloader CLI also rejects tampered TLPDB directly.
                    errors = io.StringIO()
                    with (
                        patch.dict(
                            os.environ,
                            {
                                "TEXMINI_EXPECTED_TLPDB_SHA256": expected_sha,
                                "TEXMINI_EXPECTED_TLPDB_PATH": "tlpkg/texlive.tlpdb.xz",
                            },
                        ),
                        redirect_stderr(errors),
                    ):
                        rc = _download.main(
                            [str(out_file), f"{server.url}/tlpkg/texlive.tlpdb.xz"]
                        )
                    self.assertEqual(rc, 1)
                    self.assertIn("SHA-256 integrity check failed", errors.getvalue())

    def test_non_loopback_http_remains_rejected_even_with_local_http_flag(self) -> None:
        with patch.dict(os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}):
            with self.assertRaisesRegex(model.TexMiniError, "non-HTTPS"):
                _download.download("http://example.test/tlnet/tlpkg/texlive.tlpdb.xz", Path("out"))

    def test_mirrored_asset_falls_back_to_github_release_and_verifies_sha(self) -> None:
        manifest = runtime.RuntimeManifest(
            2,
            "2099.01",
            "https://tmnet.alexmiller.phd/snapshots/tl-2099.01/tlnet",
            {"test": runtime.RuntimeAsset("TinyTeX-1-test-v2099.01.tar.xz", "a" * 64, "tar.xz")},
            snapshot_id="tl-2099.01",
            asset_base_url="https://tmnet.alexmiller.phd/snapshots/tl-2099.01/tinytex",
        )
        attempted_urls: list[str] = []
        status_messages: list[str] = []

        def fake_download(url: str, destination: Path, expected_sha256: str | None = None) -> None:
            attempted_urls.append(url)
            if len(attempted_urls) == 1:
                raise model.TexMiniError("Error: Download failed: 503")
            destination.write_bytes(b"archive")

        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "asset.tar.xz"
            with patch("texmini.runtime.download", side_effect=fake_download):
                runtime._download_runtime_asset(
                    manifest,
                    manifest.assets["test"],
                    dest,
                    SimpleNamespace(status=status_messages.append),
                )
            self.assertEqual(dest.read_bytes(), b"archive")

        self.assertEqual(len(attempted_urls), 2)
        self.assertTrue(attempted_urls[0].startswith("https://tmnet.alexmiller.phd/"))
        self.assertTrue(attempted_urls[1].startswith("https://github.com/rstudio/tinytex-releases/"))
        self.assertTrue(any("falling back" in msg.lower() for msg in status_messages))


class SnapshotScopedRuntimeTest(unittest.TestCase):
    def test_runtimes_and_package_maps_are_isolated_per_snapshot_id(self) -> None:
        with tempfile.TemporaryDirectory() as home_dir:
            fake_home = Path(home_dir)
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("pathlib.Path.home", return_value=fake_home),
            ):
                root_a = runtime.tinytex_root("tl-2026.08")
                root_b = runtime.tinytex_root("tl-2027.03")
                map_a = runtime.package_map_path("tl-2026.08")
                map_b = runtime.package_map_path("tl-2027.03")

        self.assertEqual(root_a, fake_home / ".texmini" / "runtimes" / "tl-2026.08" / "TinyTeX")
        self.assertEqual(root_b, fake_home / ".texmini" / "runtimes" / "tl-2027.03" / "TinyTeX")
        self.assertEqual(map_a, fake_home / ".texmini" / "runtimes" / "tl-2026.08" / "package-map.json")
        self.assertEqual(map_b, fake_home / ".texmini" / "runtimes" / "tl-2027.03" / "package-map.json")
        self.assertNotEqual(root_a, root_b)
        self.assertNotEqual(map_a, map_b)

    def test_legacy_tinytex_triggers_advisory_notice_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as home_dir:
            fake_home = Path(home_dir)
            legacy = fake_home / ".texmini" / "TinyTeX"
            legacy.mkdir(parents=True)
            marker = legacy / "user-marker.txt"
            marker.write_text("keep", encoding="utf-8")

            new_root = fake_home / ".texmini" / "runtimes" / "tl-2026.08" / "TinyTeX"
            messages: list[str] = []
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("pathlib.Path.home", return_value=fake_home),
            ):
                runtime._maybe_report_legacy_runtime(
                    new_root, SimpleNamespace(status=messages.append)
                )

            self.assertTrue(marker.is_file())
            self.assertEqual(len(messages), 1)
            self.assertIn("legacy managed runtime", messages[0])
            self.assertIn("left untouched", messages[0])


class LockfileWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        runtime.clear_verified_tlpdb_cache()

    def tearDown(self) -> None:
        runtime.clear_verified_tlpdb_cache()

    def test_lock_generates_canonical_project_lockfile_from_fls_and_tlpdb(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory) / "paper"
            project_dir.mkdir()
            source = project_dir / "main.tex"
            source.write_text(
                "\\documentclass{article}\n\\usepackage{geometry}\n\\begin{document}Hi\\end{document}\n",
                encoding="utf-8",
            )
            root = Path(directory) / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(
                root,
                snapshot_id="tl-2026.08",
                packages={
                    "geometry": (54080, ["texmf-dist/tex/latex/geometry/geometry.sty"]),
                    "amsmath": (70654, ["texmf-dist/tex/latex/amsmath/amsmath.sty"]),
                    "unused-other-paper": (99999, ["texmf-dist/tex/latex/other/other.sty"]),
                    "biber": (71000, []),
                    "biber.universal-darwin": (71000, ["bin/universal-darwin/biber"]),
                },
            )

            def fake_compile(_engine, _args, _root, **_kwargs):
                fls = project_dir / "main.fls"
                fls.write_text(
                    f"PWD {project_dir}\n"
                    f"INPUT {root / 'texmf-dist/tex/latex/geometry/geometry.sty'}\n"
                    f"INPUT {root / 'texmf-dist/tex/latex/amsmath/amsmath.sty'}\n"
                    f"INPUT {root / 'bin/universal-darwin/biber'}\n"
                    f"INPUT {source}\n",
                    encoding="utf-8",
                )
                (project_dir / "main.pdf").write_bytes(b"%PDF-1.5\nfake\n")
                (project_dir / "main.log").write_text("Output written on main.pdf.\n", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="")

            previous = Path.cwd()
            try:
                os.chdir(project_dir)
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    patch("texmini.build.missing_tinytex_source_files", return_value=[]),
                    patch(
                        "texmini.build.resolve_build_layout",
                        return_value=build.default_build_layout("main.tex"),
                    ),
                    patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                ):
                    outcome = build.run_tinytex_backend(
                        "pdflatex",
                        True,
                        False,
                        "main.tex",
                        ["main.tex"],
                        lock=True,
                    )
            finally:
                os.chdir(previous)

            self.assertEqual(outcome.returncode, 0)
            lock_path = project_dir / "texmini.lock"
            self.assertEqual(outcome.lockfile_written, lock_path.resolve())
            loaded = lockfile.load_lockfile(lock_path)
            self.assertEqual(loaded.snapshot_id, "tl-2026.08")
            self.assertEqual(loaded.engine, "pdflatex")
            self.assertFalse(loaded.shell_escape)
            self.assertEqual(
                [(p.name, p.revision) for p in loaded.packages],
                [("amsmath", 70654), ("biber", 71000), ("geometry", 54080)],
            )

    def test_locked_build_fetches_locked_packages_into_store_without_tlmgr(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            mirror_dir = Path(directory) / "mirror"
            tlpdb_sha = _write_fake_snapshot(
                mirror_dir / "tlnet",
                {
                    "amsmath": (70654, {"tex/latex/amsmath/amsmath.sty": b"% amsmath\n"}),
                    "geometry": (54080, {"tex/latex/geometry/geometry.sty": b"% geometry\n"}),
                },
            )

            project_dir = Path(directory) / "paper"
            project_dir.mkdir()
            source = project_dir / "main.tex"
            source.write_text("\\documentclass{article}\n\\usepackage{amsmath,geometry}\n", encoding="utf-8")

            root = Path(directory) / "runtime" / "TinyTeX"
            # Fresh runtime baseline has neither amsmath nor geometry.
            _write_fake_managed_runtime(
                root,
                snapshot_id="tl-2026.08",
                tlpdb_sha256=tlpdb_sha,
                packages={},
            )
            shared_before = _tree_digest(root)

            with _offline_tlnet(mirror_dir) as server:
                lock = model.ProjectLock(
                    schema_version=1,
                    texmini_version=__version__,
                    snapshot_id="tl-2026.08",
                    repository=server.url,
                    tlpdb_sha256=tlpdb_sha,
                    tlpdb_path="tlpkg/texlive.tlpdb.xz",
                    engine="pdflatex",
                    shell_escape=False,
                    packages=(
                        model.LockedPackage("amsmath", 70654),
                        model.LockedPackage("geometry", 54080),
                    ),
                )
                with patch.dict(os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}):
                    lockfile.write_lockfile(project_dir / "texmini.lock", lock)

                compiled_roots: list[Path] = []

                def fake_compile(_engine, _args, compile_root, **_kwargs):
                    compiled_roots.append(Path(compile_root))
                    (project_dir / "main.pdf").write_bytes(b"%PDF-1.5\nlocked\n")
                    (project_dir / "main.log").write_text("ok\n", encoding="utf-8")
                    return SimpleNamespace(returncode=0, stdout="")

                previous = Path.cwd()
                try:
                    os.chdir(project_dir)
                    for _ in range(2):
                        with (
                            patch.dict(
                                os.environ,
                                {
                                    "TEXMINI_TINYTEX_ROOT": str(root),
                                    "TEXMINI_ALLOW_LOCAL_HTTP": "1",
                                },
                            ),
                            patch(
                                "texmini.runtime.run_command",
                                side_effect=AssertionError("tlmgr must not run"),
                            ),
                            patch("texmini.build.install_tinytex_packages") as install,
                            patch(
                                "texmini.build.resolve_build_layout",
                                return_value=build.default_build_layout("main.tex"),
                            ),
                            patch("texmini.build.runtime_supports_layout_hook", return_value=False),
                            patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                        ):
                            outcome = build.run_tinytex_backend(
                                "pdflatex",
                                True,
                                False,
                                "main.tex",
                                ["main.tex"],
                                locked=True,
                            )
                        self.assertEqual(outcome.returncode, 0)
                        install.assert_not_called()
                finally:
                    os.chdir(previous)

            # One verified database download and one batch of verified containers;
            # the second locked build reuses the store and the view.
            self.assertEqual(
                sorted(server.requests),
                [
                    "/tlnet/archive/amsmath.tar.xz",
                    "/tlnet/archive/geometry.tar.xz",
                    "/tlnet/tlpkg/texlive.tlpdb.xz",
                ],
            )
            self.assertEqual(compiled_roots[0], compiled_roots[1])
            view_root = compiled_roots[0]
            self.assertTrue((view_root / "texmf-dist/tex/latex/geometry/geometry.sty").is_file())
            self.assertTrue((view_root / "texmf-dist/tex/latex/amsmath/amsmath.sty").is_file())
            self.assertIsNotNone(outcome.runtime_view)
            store = Path(directory) / "runtime" / "store"
            self.assertEqual(
                sorted(path.name.split("-r")[0] for path in store.iterdir()),
                ["amsmath", "geometry"],
            )
            # Locked builds never write to the shared runtime.
            self.assertEqual(_tree_digest(root), shared_before)

    def test_locked_build_fails_on_revision_drift_and_snapshot_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory) / "paper"
            project_dir.mkdir()
            (project_dir / "main.tex").write_text("\\documentclass{article}\n", encoding="utf-8")

            lock = model.ProjectLock(
                schema_version=1,
                texmini_version=__version__,
                snapshot_id="tl-2026.08",
                repository="https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
                tlpdb_sha256="b" * 64,
                tlpdb_path="tlpkg/texlive.tlpdb.xz",
                engine="pdflatex",
                shell_escape=False,
                packages=(model.LockedPackage("geometry", 54080),),
            )
            lockfile.write_lockfile(project_dir / "texmini.lock", lock)

            # Case 1: Revision drift
            root = Path(directory) / "drifted" / "TinyTeX"
            _write_fake_managed_runtime(
                root,
                snapshot_id="tl-2026.08",
                tlpdb_sha256="b" * 64,
                packages={"geometry": (54999, [])},
            )
            previous = Path.cwd()
            try:
                os.chdir(project_dir)
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    self.assertRaisesRegex(
                        model.TexMiniError, r"drifted from texmini\.lock.*expected r54080, found r54999"
                    ),
                ):
                    build.run_tinytex_backend(
                        "pdflatex", True, False, "main.tex", ["main.tex"], locked=True
                    )

                # Case 2: Snapshot mismatch
                wrong_root = Path(directory) / "wrong-snapshot" / "TinyTeX"
                _write_fake_managed_runtime(
                    wrong_root,
                    snapshot_id="tl-2025.01",
                    tlpdb_sha256="b" * 64,
                    packages={"geometry": (54080, [])},
                )
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(wrong_root)}),
                    self.assertRaisesRegex(
                        model.TexMiniError,
                        r"Active runtime snapshot 'tl-2025\.01' does not match texmini\.lock snapshot 'tl-2026\.08'",
                    ),
                ):
                    build.run_tinytex_backend(
                        "pdflatex", True, False, "main.tex", ["main.tex"], locked=True
                    )
            finally:
                os.chdir(previous)

    def test_locked_build_fails_cleanly_on_unlocked_missing_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory) / "paper"
            project_dir.mkdir()
            (project_dir / "main.tex").write_text(
                "\\documentclass{article}\n\\usepackage{tikz}\n", encoding="utf-8"
            )
            (project_dir / "main.log").write_text(
                "! LaTeX Error: File `tikz.sty' not found.\n", encoding="utf-8"
            )
            root = Path(directory) / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(
                root,
                snapshot_id="tl-2026.08",
                packages={"geometry": (54080, [])},
            )
            lock = model.ProjectLock(
                schema_version=1,
                texmini_version=__version__,
                snapshot_id="tl-2026.08",
                repository="https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
                tlpdb_sha256=None,
                tlpdb_path="tlpkg/texlive.tlpdb.xz",
                engine="pdflatex",
                shell_escape=False,
                packages=(model.LockedPackage("geometry", 54080),),
            )
            lockfile.write_lockfile(project_dir / "texmini.lock", lock)

            previous = Path.cwd()
            try:
                os.chdir(project_dir)
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    patch(
                        "texmini.build.missing_tinytex_source_files",
                        return_value=["tikz.sty"],
                    ),
                    patch(
                        "texmini.build.resolve_build_layout",
                        return_value=build.default_build_layout("main.tex"),
                    ),
                    patch("texmini.build.runtime_supports_layout_hook", return_value=False),
                    patch("texmini.build.install_tinytex_packages") as install,
                    patch(
                        "texmini.build.run_tinytex_compile",
                        return_value=SimpleNamespace(returncode=1, stdout="failed"),
                    ),
                ):
                    outcome = build.run_tinytex_backend(
                        "pdflatex", True, False, "main.tex", ["main.tex"], locked=True
                    )
            finally:
                os.chdir(previous)

            install.assert_not_called()
            self.assertEqual(outcome.returncode, 1)
            self.assertEqual(outcome.failure_kind, model.FailureKind.LOCK_DRIFT)
            errors = io.StringIO()
            with redirect_stderr(errors):
                reporting.report_failure(outcome, "main.tex", True, reporting.Reporter())
            self.assertIn("tikz.sty", errors.getvalue())
            self.assertIn("texmini --lock main.tex", errors.getvalue())

    def test_lock_with_clean_writes_lockfile_before_removing_fls(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory) / "paper"
            project_dir.mkdir()
            source = project_dir / "main.tex"
            source.write_text("\\documentclass{article}\n", encoding="utf-8")
            root = Path(directory) / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(
                root,
                snapshot_id="tl-2026.08",
                packages={"geometry": (54080, ["texmf-dist/tex/latex/geometry/geometry.sty"])},
            )

            def fake_compile(*_args, **_kwargs):
                (project_dir / "main.fls").write_text(
                    f"PWD {project_dir}\n"
                    f"INPUT {root / 'texmf-dist/tex/latex/geometry/geometry.sty'}\n",
                    encoding="utf-8",
                )
                (project_dir / "main.aux").write_text("aux", encoding="utf-8")
                (project_dir / "main.pdf").write_bytes(b"%PDF-1.5\nok\n")
                (project_dir / "main.log").write_text("ok\n", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="")

            output = io.StringIO()
            previous = Path.cwd()
            try:
                os.chdir(project_dir)
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    patch("texmini.build.missing_tinytex_source_files", return_value=[]),
                    patch(
                        "texmini.build.resolve_build_layout",
                        return_value=build.default_build_layout("main.tex"),
                    ),
                    patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                    redirect_stdout(output),
                ):
                    rc = cli.main(["--lock", "--clean", "main.tex"])
            finally:
                os.chdir(previous)

            self.assertEqual(rc, 0)
            self.assertFalse((project_dir / "main.fls").exists())
            self.assertFalse((project_dir / "main.aux").exists())
            loaded = lockfile.load_lockfile(project_dir / "texmini.lock")
            self.assertEqual([(p.name, p.revision) for p in loaded.packages], [("geometry", 54080)])
            self.assertIn("Wrote texmini.lock", output.getvalue())

    def test_locked_enforces_lockfile_presence_engine_and_shell_escape(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory) / "paper"
            project_dir.mkdir()
            (project_dir / "main.tex").write_text("\\documentclass{article}\n", encoding="utf-8")
            root = Path(directory) / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, snapshot_id="tl-2026.08", packages={})

            previous = Path.cwd()
            try:
                os.chdir(project_dir)
                # Missing lockfile
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    self.assertRaisesRegex(model.TexMiniError, "Lockfile 'texmini.lock' not found"),
                ):
                    build.run_tinytex_backend(
                        "pdflatex", True, False, "main.tex", ["main.tex"], locked=True
                    )

                lock = model.ProjectLock(
                    schema_version=1,
                    texmini_version=__version__,
                    snapshot_id="tl-2026.08",
                    repository="https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
                    tlpdb_sha256=None,
                    tlpdb_path="tlpkg/texlive.tlpdb.xz",
                    engine="lualatex",
                    shell_escape=False,
                    packages=(),
                )
                lockfile.write_lockfile(project_dir / "texmini.lock", lock)

                # Explicit engine conflict
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    self.assertRaisesRegex(
                        model.TexMiniError, "--engine pdflatex conflicts with texmini.lock engine 'lualatex'"
                    ),
                ):
                    build.run_tinytex_backend(
                        "pdflatex",
                        True,
                        False,
                        "main.tex",
                        ["main.tex"],
                        locked=True,
                        explicit_engine="pdflatex",
                    )

                # Disallowed --shell-escape
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    self.assertRaisesRegex(
                        model.TexMiniError, "--shell-escape is not permitted by texmini.lock"
                    ),
                ):
                    build.run_tinytex_backend(
                        "lualatex",
                        True,
                        False,
                        "main.tex",
                        ["-shell-escape", "main.tex"],
                        locked=True,
                        shell_escape=True,
                    )

                # Omitting --engine automatically selects lock.engine via cli.main
                compiled_engines: list[str] = []

                def fake_compile(engine, *_args, **_kwargs):
                    compiled_engines.append(engine)
                    (project_dir / "main.pdf").write_bytes(b"%PDF-1.5\nok\n")
                    (project_dir / "main.log").write_text("ok\n", encoding="utf-8")
                    return SimpleNamespace(returncode=0, stdout="")

                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    patch(
                        "texmini.build.resolve_build_layout",
                        return_value=build.default_build_layout("main.tex"),
                    ),
                    patch("texmini.build.runtime_supports_layout_hook", return_value=False),
                    patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                    redirect_stdout(io.StringIO()),
                ):
                    rc = cli.main(["--locked", "main.tex"])
                self.assertEqual(rc, 0)
                self.assertEqual(compiled_engines, ["lualatex"])
            finally:
                os.chdir(previous)


class ReproducibleAndHermeticTest(unittest.TestCase):
    def test_source_date_epoch_precedence_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text("hi", encoding="utf-8")

            with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1700000000"}):
                self.assertEqual(build.resolve_source_date_epoch(source), "1700000000")

            with (
                patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "not-a-timestamp"}),
                self.assertRaisesRegex(model.TexMiniError, "SOURCE_DATE_EPOCH"),
            ):
                build.resolve_source_date_epoch(source)

            with (
                patch.dict(os.environ, {}, clear=True),
                patch(
                    "texmini.build.subprocess.run",
                    return_value=SimpleNamespace(returncode=0, stdout="1720000000\n"),
                ),
            ):
                self.assertEqual(build.resolve_source_date_epoch(source), "1720000000")

            with (
                patch.dict(os.environ, {}, clear=True),
                patch(
                    "texmini.build.subprocess.run",
                    return_value=SimpleNamespace(returncode=128, stdout=""),
                ),
            ):
                self.assertEqual(build.resolve_source_date_epoch(source), "0")

    def test_reproducible_mode_produces_byte_identical_pdfs_across_runs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory) / "paper"
            project_dir.mkdir()
            source = project_dir / "main.tex"
            source.write_text("\\documentclass{article}\n\\begin{document}\\today\\end{document}\n", encoding="utf-8")
            root = Path(directory) / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root)

            seen_envs: list[dict[str, str]] = []

            def deterministic_pdf_compile(_engine, _args, _root, **kwargs):
                env = kwargs["env"]
                seen_envs.append(
                    {
                        "SOURCE_DATE_EPOCH": env.get("SOURCE_DATE_EPOCH", ""),
                        "FORCE_SOURCE_DATE": env.get("FORCE_SOURCE_DATE", ""),
                        "TZ": env.get("TZ", ""),
                    }
                )
                # Simulate pdfTeX embedding CreationDate from SOURCE_DATE_EPOCH when FORCE_SOURCE_DATE=1.
                stamp = (
                    f"{env['SOURCE_DATE_EPOCH']}:{env['TZ']}"
                    if env.get("FORCE_SOURCE_DATE") == "1"
                    else str(os.urandom(8))
                )
                (project_dir / "main.pdf").write_bytes(f"%PDF-1.5\n/CreationDate ({stamp})\n".encode())
                (project_dir / "main.log").write_text("ok\n", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="")

            digests: list[str] = []
            previous = Path.cwd()
            try:
                os.chdir(project_dir)
                for _ in range(2):
                    with (
                        patch.dict(
                            os.environ,
                            {
                                "TEXMINI_TINYTEX_ROOT": str(root),
                                "SOURCE_DATE_EPOCH": "1704067200",
                            },
                        ),
                        patch("texmini.build.missing_tinytex_source_files", return_value=[]),
                        patch(
                            "texmini.build.resolve_build_layout",
                            return_value=build.default_build_layout("main.tex"),
                        ),
                        patch("texmini.build.run_tinytex_compile", side_effect=deterministic_pdf_compile),
                    ):
                        outcome = build.run_tinytex_backend(
                            "pdflatex",
                            True,
                            False,
                            "main.tex",
                            ["main.tex"],
                            reproducible=True,
                        )
                    self.assertEqual(outcome.returncode, 0)
                    digests.append(hashlib.sha256((project_dir / "main.pdf").read_bytes()).hexdigest())
            finally:
                os.chdir(previous)

            self.assertEqual(digests[0], digests[1])
            self.assertEqual(
                seen_envs,
                [
                    {"SOURCE_DATE_EPOCH": "1704067200", "FORCE_SOURCE_DATE": "1", "TZ": "UTC"},
                    {"SOURCE_DATE_EPOCH": "1704067200", "FORCE_SOURCE_DATE": "1", "TZ": "UTC"},
                ],
            )

    def test_system_font_leak_detection_distinguishes_os_managed_and_project_fonts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "runtime"
            project_dir = base / "project"
            os_fonts = base / "os-fonts"
            for folder in (root / "texmf-dist/fonts", project_dir / "fonts", os_fonts):
                folder.mkdir(parents=True)

            managed_font = root / "texmf-dist/fonts/lmroman10.otf"
            project_font = project_dir / "fonts/CustomBrand.ttf"
            system_font_fls = os_fonts / "SystemSans.ttf"
            system_font_log = os_fonts / "Times New Roman.ttc"
            for f in (managed_font, project_font, system_font_fls, system_font_log):
                f.write_bytes(b"font")

            recorder = project_dir / "paper.fls"
            recorder.write_text(
                f"PWD {project_dir}\n"
                f"INPUT {managed_font}\n"
                f"INPUT {project_font}\n"
                f"INPUT {system_font_fls}\n",
                encoding="utf-8",
            )
            log = project_dir / "paper.log"
            log.write_text(
                f"luaotfload | load : <{system_font_log}>\n"
                f"({managed_font})\n",
                encoding="utf-8",
            )

            leaks = fonts.detect_system_font_leaks(root, recorder, log, project_root=project_dir)
            self.assertEqual(
                leaks,
                sorted([str(system_font_fls.resolve()), str(system_font_log.resolve())]),
            )

    def test_host_leakage_warns_under_reproducible_and_fails_under_reproducible_locked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project_dir = Path(directory) / "paper"
            project_dir.mkdir()
            (project_dir / "main.tex").write_text("\\documentclass{article}\n", encoding="utf-8")
            os_font = Path(directory) / "SystemFont.otf"
            os_font.write_bytes(b"font")
            root = Path(directory) / "runtime" / "TinyTeX"
            _write_fake_managed_runtime(root, snapshot_id="tl-2026.08", packages={})

            lock = model.ProjectLock(
                schema_version=1,
                texmini_version=__version__,
                snapshot_id="tl-2026.08",
                repository="https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
                tlpdb_sha256=None,
                tlpdb_path="tlpkg/texlive.tlpdb.xz",
                engine="lualatex",
                shell_escape=True,
                packages=(),
            )
            lockfile.write_lockfile(project_dir / "texmini.lock", lock)

            def fake_compile(*_args, **_kwargs):
                (project_dir / "main.pdf").write_bytes(b"%PDF-1.5\nok\n")
                (project_dir / "main.fls").write_text(
                    f"PWD {project_dir}\nINPUT {os_font}\n", encoding="utf-8"
                )
                (project_dir / "main.log").write_text("ok\n", encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="")

            previous = Path.cwd()
            try:
                os.chdir(project_dir)
                # 1. --reproducible alone warns on system font & --shell-escape but succeeds
                warnings_buf = io.StringIO()
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    patch("texmini.build.missing_tinytex_source_files", return_value=[]),
                    patch(
                        "texmini.build.resolve_build_layout",
                        return_value=build.default_build_layout("main.tex"),
                    ),
                    patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                    redirect_stderr(warnings_buf),
                ):
                    outcome_warn = build.run_tinytex_backend(
                        "lualatex",
                        True,
                        False,
                        "main.tex",
                        ["-shell-escape", "main.tex"],
                        reproducible=True,
                        shell_escape=True,
                    )
                self.assertEqual(outcome_warn.returncode, 0)
                self.assertIn("--shell-escape", warnings_buf.getvalue())
                self.assertIn("SystemFont.otf", warnings_buf.getvalue())

                # 2. --reproducible --locked rejects --shell-escape before compiling
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    patch("texmini.build.run_tinytex_compile") as compile_mock,
                ):
                    outcome_se = build.run_tinytex_backend(
                        "lualatex",
                        True,
                        False,
                        "main.tex",
                        ["-shell-escape", "main.tex"],
                        locked=True,
                        reproducible=True,
                        shell_escape=True,
                    )
                self.assertEqual(outcome_se.returncode, 1)
                self.assertEqual(outcome_se.failure_kind, model.FailureKind.HERMETIC_VIOLATION)
                compile_mock.assert_not_called()

                # 3. --reproducible --locked rejects OS system fonts after compiling
                with (
                    patch.dict(os.environ, {"TEXMINI_TINYTEX_ROOT": str(root)}),
                    patch("texmini.build.missing_tinytex_source_files", return_value=[]),
                    patch(
                        "texmini.build.resolve_build_layout",
                        return_value=build.default_build_layout("main.tex"),
                    ),
                    patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                ):
                    outcome_font = build.run_tinytex_backend(
                        "lualatex",
                        True,
                        False,
                        "main.tex",
                        ["main.tex"],
                        locked=True,
                        reproducible=True,
                    )
                self.assertEqual(outcome_font.returncode, 1)
                self.assertEqual(outcome_font.failure_kind, model.FailureKind.HERMETIC_VIOLATION)
                self.assertTrue(any("SystemFont.otf" in leak for leak in outcome_font.host_leaks))
            finally:
                os.chdir(previous)

    def test_cli_parses_lock_locked_reproducible_and_rejects_conflicts(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg = cli.parse_args(["--lock", "--hermetic", "paper.tex"])
            self.assertTrue(cfg.lock)
            self.assertFalse(cfg.locked)
            self.assertTrue(cfg.reproducible)

            cfg_locked = cli.parse_args(["--locked", "--reproducible", "paper.tex"])
            self.assertFalse(cfg_locked.lock)
            self.assertTrue(cfg_locked.locked)
            self.assertTrue(cfg_locked.reproducible)

            with self.assertRaisesRegex(model.TexMiniError, "--lock and --locked"):
                cli.parse_args(["--lock", "--locked", "paper.tex"])
            with self.assertRaisesRegex(model.TexMiniError, "--lock cannot be combined with --watch"):
                cli.parse_args(["--lock", "--watch", "paper.tex"])

        with patch.dict(os.environ, {"TEXMINI_REPRODUCIBLE": "true"}, clear=True):
            self.assertTrue(cli.parse_args(["paper.tex"]).reproducible)

    def test_report_failure_surfaces_all_hermetic_violation_leaks(self) -> None:
        outcome = model.BuildOutcome(
            1,
            0.1,
            False,
            failure_kind=model.FailureKind.HERMETIC_VIOLATION,
            primary_error=model.PrimaryError("Hermetic locked build rejected: leak-1"),
            host_leaks=("leak-1", "Loaded OS system font outside managed runtime: /System/Library/Fonts/Arial.ttf"),
        )
        errors = io.StringIO()
        with redirect_stderr(errors):
            reporting.report_failure(outcome, "paper.tex", True, reporting.Reporter())
        text = errors.getvalue()
        self.assertIn("leak-1", text)
        self.assertIn("/System/Library/Fonts/Arial.ttf", text)
        self.assertIn("Hermetic locked builds disallow", text)

    def test_real_pdflatex_reproducible_byte_identical_pdf_if_runtime_available(self) -> None:
        candidates = [
            runtime.tinytex_root(),
            runtime.legacy_tinytex_root(),
        ]
        managed_root = next(
            (root for root in candidates if root.is_dir() and runtime.managed_executable(root, "pdflatex")),
            None,
        )
        if managed_root is None:
            self.skipTest("No pre-installed TinyTeX runtime available locally")

        with tempfile.TemporaryDirectory() as directory:
            digests: list[str] = []
            for run_index in range(2):
                run_dir = Path(directory) / f"run-{run_index}"
                run_dir.mkdir()
                (run_dir / "paper.tex").write_text(
                    "\\documentclass{article}\n"
                    "\\begin{document}\n"
                    "Deterministic build on \\today.\n"
                    "\\end{document}\n",
                    encoding="utf-8",
                )
                previous = Path.cwd()
                try:
                    os.chdir(run_dir)
                    with (
                        patch.dict(
                            os.environ,
                            {
                                "TEXMINI_TINYTEX_ROOT": str(managed_root),
                                "SOURCE_DATE_EPOCH": "1704067200",
                            },
                        ),
                        redirect_stdout(io.StringIO()),
                        redirect_stderr(io.StringIO()),
                    ):
                        rc = cli.main(["--reproducible", "--no-install", "paper.tex"])
                finally:
                    os.chdir(previous)
                self.assertEqual(rc, 0)
                digests.append(
                    hashlib.sha256((run_dir / "paper.pdf").read_bytes()).hexdigest()
                )
            self.assertEqual(digests[0], digests[1])


class SyncTlnetSnapshotScriptTest(unittest.TestCase):
    def test_upload_requires_the_exact_archives_in_the_compressed_database(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tlnet = Path(directory)
            archive = tlnet / "archive"
            archive.mkdir()
            database = tlnet / "tlpkg" / "texlive.tlpdb"
            database.parent.mkdir()
            entries = ["name pdftex.windows"]
            for field, suffix in (("", ""), ("doc", ".doc"), ("src", ".source")):
                payload = f"payload{suffix}".encode()
                (archive / f"pdftex.windows{suffix}.tar.xz").write_bytes(payload)
                entries.append(f"{field}containerchecksum {hashlib.sha512(payload).hexdigest()}")
            database.write_bytes("\n".join(entries).encode())
            database.with_suffix(".tlpdb.xz").write_bytes(lzma.compress(database.read_bytes()))
            sync_tlnet_snapshot.verify_archives(tlnet, runtime.DEFAULT_TLPDB_PATH)

            binary = archive / "pdftex.windows.tar.xz"
            binary.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "SHA-512 mismatch"):
                sync_tlnet_snapshot.verify_archives(tlnet, runtime.DEFAULT_TLPDB_PATH)
            binary.unlink()
            with self.assertRaisesRegex(ValueError, "Missing TeX Live archive"):
                sync_tlnet_snapshot.verify_archives(tlnet, runtime.DEFAULT_TLPDB_PATH)

    def test_sync_script_computes_tlpdb_sha256_and_writes_valid_v2_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            local_tlnet = base / "tlnet"
            (local_tlnet / "tlpkg").mkdir(parents=True)
            (local_tlnet / "archive").mkdir(parents=True)
            tlpdb_bytes = b"simulated-texlive-tlpdb-xz-snapshot"
            (local_tlnet / "tlpkg" / "texlive.tlpdb.xz").write_bytes(tlpdb_bytes)
            (local_tlnet / "archive" / "geometry.tar.xz").write_bytes(b"pkg")

            manifest_copy = base / "runtime_manifest.json"
            shutil.copyfile(
                ROOT / "src" / "texmini" / "runtime_manifest.json", manifest_copy
            )

            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "sync_tlnet_snapshot.py"),
                    "--snapshot-id",
                    "tl-2026.08",
                    "--local-tlnet",
                    str(local_tlnet),
                    "--public-base-url",
                    "https://tmnet.alexmiller.phd",
                    "--skip-upload",
                    "--manifest",
                    str(manifest_copy),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            written = json.loads(manifest_copy.read_text(encoding="utf-8"))
            parsed = runtime._parse_runtime_manifest(written)

            self.assertEqual(parsed.schema_version, 2)
            self.assertEqual(parsed.snapshot_id, "tl-2026.08")
            self.assertEqual(
                parsed.repository,
                "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
            )
            self.assertEqual(
                parsed.tlpdb_sha256, hashlib.sha256(tlpdb_bytes).hexdigest()
            )


if __name__ == "__main__":
    unittest.main()
