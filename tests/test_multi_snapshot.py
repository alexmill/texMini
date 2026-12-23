"""Offline unit tests for multi-snapshot manifest compatibility and Windows tar.xz assets."""

from __future__ import annotations

import hashlib
import io
import json
import lzma
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from texmini import build, bundle, lockfile, model, receipt, runtime, verify, view


def _make_snapshot_dict(
    snapshot_id: str,
    tinytex_version: str,
    digest_char: str,
    *,
    windows_format: str = "windows-sfx",
    tlpdb_sha256: str | None = None,
) -> dict[str, object]:
    win_filename = (
        f"TinyTeX-1-windows-x86_64-v{tinytex_version}.tar.xz"
        if windows_format == "tar.xz"
        else f"TinyTeX-1-windows-v{tinytex_version}.exe"
    )
    return {
        "schema_version": 2,
        "snapshot_id": snapshot_id,
        "tinytex_version": tinytex_version,
        "repository": f"https://tmnet.example.test/snapshots/{snapshot_id}/tlnet",
        "tlpdb_sha256": tlpdb_sha256 or (digest_char * 64),
        "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
        "asset_base_url": f"https://tmnet.example.test/snapshots/{snapshot_id}/tinytex",
        "assets": {
            "darwin": {
                "filename": f"TinyTeX-1-darwin-v{tinytex_version}.tar.xz",
                "sha256": digest_char * 64,
                "format": "tar.xz",
            },
            "linux-x86_64": {
                "filename": f"TinyTeX-1-linux-x86_64-v{tinytex_version}.tar.xz",
                "sha256": digest_char * 64,
                "format": "tar.xz",
            },
            "linux-arm64": {
                "filename": f"TinyTeX-1-linux-arm64-v{tinytex_version}.tar.xz",
                "sha256": digest_char * 64,
                "format": "tar.xz",
            },
            "linuxmusl-x86_64": {
                "filename": f"TinyTeX-1-linuxmusl-x86_64-v{tinytex_version}.tar.xz",
                "sha256": digest_char * 64,
                "format": "tar.xz",
            },
            "windows-x86_64": {
                "filename": win_filename,
                "sha256": digest_char * 64,
                "format": windows_format,
            },
        },
    }


def _make_tar_xz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:xz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o755 if "/bin/" in name else 0o644
            archive.addfile(info, io.BytesIO(content))
    return buf.getvalue()


class MultiSnapshotManifestTest(unittest.TestCase):
    def test_v2_manifest_parses_historical_snapshots_and_resolves_both(self) -> None:
        old_snap = _make_snapshot_dict("tl-2026.08", "2026.08", "a")
        old_entry = {k: v for k, v in old_snap.items() if k != "schema_version"}
        new_data = _make_snapshot_dict("tl-2027.01", "2027.01", "b")
        new_data["snapshots"] = {"tl-2026.08": old_entry}

        manifest = runtime._parse_runtime_manifest(new_data)
        self.assertEqual(manifest.snapshot_id, "tl-2027.01")
        self.assertEqual(manifest.known_snapshots, ("tl-2027.01", "tl-2026.08"))

        resolved_default = runtime.resolve_snapshot_manifest("tl-2027.01", manifest)
        self.assertIs(resolved_default, manifest)

        resolved_old = runtime.resolve_snapshot_manifest("tl-2026.08", manifest)
        self.assertIsNotNone(resolved_old)
        assert resolved_old is not None
        self.assertEqual(resolved_old.snapshot_id, "tl-2026.08")
        self.assertEqual(resolved_old.tinytex_version, "2026.08")
        self.assertEqual(resolved_old.tlpdb_sha256, "a" * 64)
        self.assertEqual(
            resolved_old.repository,
            "https://tmnet.example.test/snapshots/tl-2026.08/tlnet",
        )
        self.assertIsNone(runtime.resolve_snapshot_manifest("tl-2025.01", manifest))

    def test_v3_registry_manifest_parses_default_and_historical_snapshots(self) -> None:
        old_entry = {
            k: v
            for k, v in _make_snapshot_dict("tl-2026.08", "2026.08", "a").items()
            if k != "schema_version"
        }
        new_entry = {
            k: v
            for k, v in _make_snapshot_dict("tl-2027.01", "2027.01", "b").items()
            if k != "schema_version"
        }
        v3_data = {
            "schema_version": 3,
            "default_snapshot": "tl-2027.01",
            "snapshots": {
                "tl-2027.01": new_entry,
                "tl-2026.08": old_entry,
            },
        }
        manifest = runtime._parse_runtime_manifest(v3_data)
        self.assertEqual(manifest.schema_version, 3)
        self.assertEqual(manifest.snapshot_id, "tl-2027.01")
        self.assertEqual(manifest.known_snapshots, ("tl-2027.01", "tl-2026.08"))
        self.assertEqual(manifest.snapshot("tl-2026.08").tinytex_version, "2026.08")  # type: ignore[union-attr]

    def test_windows_tar_xz_asset_format_is_supported_alongside_sfx(self) -> None:
        tar_data = _make_snapshot_dict(
            "tl-2027.01", "2027.01", "c", windows_format="tar.xz"
        )
        parsed = runtime._parse_runtime_manifest(tar_data)
        win = parsed.assets["windows-x86_64"]
        self.assertEqual(win.format, "tar.xz")
        self.assertEqual(win.filename, "TinyTeX-1-windows-x86_64-v2027.01.tar.xz")

        # Short filename variant is also accepted for tar.xz.
        tar_data["assets"]["windows-x86_64"]["filename"] = (  # type: ignore[index]
            "TinyTeX-1-windows-v2027.01.tar.xz"
        )
        parsed_short = runtime._parse_runtime_manifest(tar_data)
        self.assertEqual(
            parsed_short.assets["windows-x86_64"].filename,
            "TinyTeX-1-windows-v2027.01.tar.xz",
        )

        # Mismatched .exe filename with tar.xz format is still rejected.
        bad_data = _make_snapshot_dict("tl-2027.01", "2027.01", "c", windows_format="windows-sfx")
        bad_data["assets"]["windows-x86_64"]["format"] = "tar.xz"  # type: ignore[index]
        with self.assertRaisesRegex(model.TexMiniError, "Invalid TinyTeX runtime manifest"):
            runtime._parse_runtime_manifest(bad_data)

    def test_install_tinytex_runtime_extracts_windows_tar_xz(self) -> None:
        archive_bytes = _make_tar_xz(
            {
                "TinyTeX/bin/windows/latexmk.exe": b"latexmk",
                "TinyTeX/bin/windows/tlmgr.bat": b"tlmgr",
                "TinyTeX/bin/windows/kpsewhich.exe": b"kpsewhich",
                "TinyTeX/bin/windows/pdflatex.exe": b"pdflatex",
                "TinyTeX/bin/windows/lualatex.exe": b"lualatex",
                "TinyTeX/bin/windows/runscript.tlu": b"runscript",
                "TinyTeX/tlpkg/tlperl/bin/perl.exe": b"perl",
            }
        )
        digest = hashlib.sha256(archive_bytes).hexdigest()
        data = _make_snapshot_dict("tl-2027.01", "2027.01", "c", windows_format="tar.xz")
        data["assets"]["windows-x86_64"]["sha256"] = digest  # type: ignore[index]
        manifest = runtime._parse_runtime_manifest(data)

        def fake_download(_manifest, _asset, destination, _reporter, source=None):
            Path(destination).write_bytes(archive_bytes)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "TinyTeX"
            with (
                patch("texmini.runtime.tinytex_platform_key", return_value="windows-x86_64"),
                patch("texmini.runtime._platform_tool_names", side_effect=lambda c: (c, f"{c}.exe", f"{c}.bat")),
                patch("texmini.runtime._download_runtime_asset", side_effect=fake_download),
                patch("texmini.runtime.load_runtime_manifest", return_value=manifest),
            ):
                runtime.install_tinytex_runtime(root, manifest=manifest)
            self.assertTrue((root / "bin" / "windows" / "pdflatex.exe").is_file())
            meta = runtime.read_runtime_metadata(root)
            assert meta is not None
            self.assertEqual(meta["snapshot_id"], "tl-2027.01")
            self.assertEqual(meta["asset"], "TinyTeX-1-windows-x86_64-v2027.01.tar.xz")


class HistoricalSnapshotBuildAndVerifyTest(unittest.TestCase):
    def _build_two_snapshot_manifest(self, old_tlpdb_sha: str, old_asset_sha: str):
        old_snap = _make_snapshot_dict(
            "tl-2026.08", "2026.08", "1", tlpdb_sha256=old_tlpdb_sha
        )
        for asset in old_snap["assets"].values():  # type: ignore[union-attr]
            asset["sha256"] = old_asset_sha
        old_entry = {k: v for k, v in old_snap.items() if k != "schema_version"}
        new_data = _make_snapshot_dict("tl-2027.01", "2027.01", "2")
        new_data["snapshots"] = {"tl-2026.08": old_entry}
        return runtime._parse_runtime_manifest(new_data)

    def test_newer_default_manifest_builds_bundles_and_verifies_historical_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pkg_payload = _make_tar_xz(
                {"tex/latex/mypkg/mypkg.sty": b"\\ProvidesPackage{mypkg}\n"}
            )
            pkg_sha512 = hashlib.sha512(pkg_payload).hexdigest()
            tlpdb_text = (
                "name 00texlive.installation\n"
                "depend setting_available_architectures:universal-darwin\n\n"
                "name latex\n"
                "revision 100\n"
                "runfiles size=1\n"
                " texmf-dist/tex/latex/base/article.cls\n\n"
                "name mypkg\n"
                "revision 42\n"
                "relocated 1\n"
                f"containerchecksum {pkg_sha512}\n"
                "runfiles size=1\n"
                " RELOC/tex/latex/mypkg/mypkg.sty\n\n"
            )
            tlpdb_xz = lzma.compress(tlpdb_text.encode("utf-8"))
            tlpdb_sha256 = hashlib.sha256(tlpdb_xz).hexdigest()

            baseline_tlpdb = (
                "name 00texlive.installation\n"
                "depend setting_available_architectures:universal-darwin\n\n"
                "name latex\n"
                "revision 100\n"
                "runfiles size=1\n"
                " texmf-dist/tex/latex/base/article.cls\n"
                "binfiles arch=universal-darwin size=1\n"
                " bin/universal-darwin/latexmk\n"
                " bin/universal-darwin/tlmgr\n"
                " bin/universal-darwin/kpsewhich\n"
                " bin/universal-darwin/pdflatex\n"
                " bin/universal-darwin/lualatex\n\n"
            )
            asset_bytes = _make_tar_xz(
                {
                    "TinyTeX/bin/universal-darwin/latexmk": b"#!/bin/sh\n",
                    "TinyTeX/bin/universal-darwin/tlmgr": b"#!/bin/sh\n",
                    "TinyTeX/bin/universal-darwin/kpsewhich": b"#!/bin/sh\n",
                    "TinyTeX/bin/universal-darwin/pdflatex": b"#!/bin/sh\n",
                    "TinyTeX/bin/universal-darwin/lualatex": b"#!/bin/sh\n",
                    "TinyTeX/tlpkg/texlive.tlpdb": baseline_tlpdb.encode("utf-8"),
                    "TinyTeX/texmf-dist/tex/latex/base/article.cls": b"\\ProvidesClass{article}\n",
                }
            )
            asset_sha256 = hashlib.sha256(asset_bytes).hexdigest()
            manifest = self._build_two_snapshot_manifest(tlpdb_sha256, asset_sha256)

            # Project locked to historical tl-2026.08 while default manifest is tl-2027.01.
            project = base / "paper"
            project.mkdir()
            (project / ".git").mkdir()
            tex = project / "paper.tex"
            tex.write_text("\\documentclass{article}\\usepackage{mypkg}\\begin{document}Hi\\end{document}\n")
            old_lock = model.ProjectLock(
                schema_version=1,
                texmini_version="0.7.1",
                snapshot_id="tl-2026.08",
                repository="https://tmnet.example.test/snapshots/tl-2026.08/tlnet",
                tlpdb_sha256=tlpdb_sha256,
                tlpdb_path="tlpkg/texlive.tlpdb.xz",
                engine="pdflatex",
                shell_escape=False,
                packages=(
                    model.LockedPackage("latex", 100),
                    model.LockedPackage("mypkg", 42),
                ),
            )
            lockfile.write_lockfile(project / "texmini.lock", old_lock)

            # Unknown snapshot still fails with helpful message naming known snapshots.
            unknown_lock = model.ProjectLock(**{**old_lock.__dict__, "snapshot_id": "tl-2020.01"})
            with self.assertRaisesRegex(model.TexMiniError, "known snapshots: tl-2027.01, tl-2026.08"):
                lockfile.validate_runtime_for_lock(base / "missing", unknown_lock, manifest)

            # Historical tl-2026.08 validates cleanly against the newer default manifest!
            home = base / "home"
            home.mkdir()
            hist_root = home / ".texmini" / "runtimes" / "tl-2026.08" / "TinyTeX"
            lockfile.validate_runtime_for_lock(hist_root, old_lock, manifest)

            # Simulate snapshot downloads for tl-2026.08 only (refusing tl-2027.01!).
            def fake_download(url, destination, expected_sha256=None, *, expected_sha512=None):
                self.assertIn("tl-2026.08", url)
                if url.endswith("texlive.tlpdb.xz"):
                    payload = tlpdb_xz
                elif url.endswith("mypkg.tar.xz"):
                    payload = pkg_payload
                elif url.endswith("TinyTeX-1-darwin-v2026.08.tar.xz"):
                    payload = asset_bytes
                else:
                    raise AssertionError(f"Unexpected URL: {url}")
                Path(destination).write_bytes(payload)

            def fake_compile(engine, latexmk_args, root, force=False, env=None, reporter=None, cwd=None):
                work = Path(cwd or Path.cwd())
                (work / "paper.pdf").write_bytes(b"%PDF-1.5 deterministic historical build\n")
                (work / "paper.log").write_text("restricted \\write18 enabled.\n**paper.tex\n")
                (work / "paper.fls").write_text(
                    f"PWD {work.resolve()}\nINPUT paper.tex\nOUTPUT paper.pdf\nOUTPUT paper.log\n"
                )
                return unittest.mock.MagicMock(returncode=0, stdout="", stderr="")

            def fake_layout(engine, latexmk_args, tex_file, env, reporter):
                return model.BuildLayout.beside_source(os.fspath(Path.cwd() / tex_file))

            previous = Path.cwd()
            os.chdir(project)
            try:
                with (
                    patch("pathlib.Path.home", return_value=home),
                    patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1767225600", "TZ": "UTC"}),
                    patch("texmini.runtime.load_runtime_manifest", return_value=manifest),
                    patch("texmini.build.load_runtime_manifest", return_value=manifest),
                    patch("texmini.runtime.tinytex_platform_key", return_value="darwin"),
                    patch("texmini.build.tinytex_platform_key", return_value="darwin"),
                    patch("texmini.verify.tinytex_platform_key" if hasattr(verify, "tinytex_platform_key") else "texmini.runtime.tinytex_platform_key", return_value="darwin"),
                    patch("texmini.runtime.check_runtime_prerequisites"),
                    patch("texmini.runtime.download", side_effect=fake_download),
                    patch("texmini.build.resolve_build_layout", side_effect=fake_layout),
                    patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                ):
                    os.environ.pop("TEXMINI_TINYTEX_ROOT", None)
                    os.environ.pop("TEXMINI_STATE_DIR", None)
                    # 1. Build locked + reproducible + receipt under newer default manifest.
                    outcome = build.run_tinytex_backend(
                        "pdflatex",
                        True,
                        False,
                        "paper.tex",
                        ["paper.tex"],
                        locked=True,
                        reproducible=True,
                        receipt=project / "paper.receipt.json",
                    )
                    self.assertEqual(outcome.returncode, 0, outcome)
                    self.assertTrue(hist_root.is_dir())
                    self.assertEqual(
                        runtime.read_runtime_metadata(hist_root)["snapshot_id"],  # type: ignore[index]
                        "tl-2026.08",
                    )
                    self.assertTrue((project / "paper.receipt.json").is_file())

                    # 2. Bundle historical lock under newer default manifest.
                    bundle_out = base / "hist-bundle.tar"
                    b_res = bundle.create_bundle(
                        "paper.tex",
                        bundle_out,
                        platforms=["darwin"],
                        include_runtime=True,
                    )
                    self.assertEqual(b_res.index["snapshot_id"], "tl-2026.08")
                    with bundle.BundleSource.open(bundle_out) as src:
                        verified = bundle.verify_bundle(src, old_lock, manifest)
                        self.assertIn("TinyTeX-1-darwin-v2026.08.tar.xz", verified.runtime_assets)

                    # 3. Verify receipt transparently against the historical snapshot (online & offline bundle!).
                    v_online = verify.verify_document("paper.tex", platform_key=lambda: "darwin")
                    self.assertEqual(v_online.status, "verified", v_online.message)

                    fresh_state = base / "fresh-offline-state"
                    fresh_state.mkdir()
                    with patch.dict(os.environ, {"TEXMINI_STATE_DIR": str(fresh_state)}):
                        v_offline = verify.verify_document(
                            "paper.tex",
                            offline=True,
                            bundle=str(bundle_out),
                            platform_key=lambda: "darwin",
                        )
                    self.assertEqual(v_offline.status, "verified", v_offline.message)
            finally:
                os.chdir(previous)


if __name__ == "__main__":
    unittest.main()
