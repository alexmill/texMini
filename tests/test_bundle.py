"""Offline tests for archival bundles and air-gapped locked builds (Milestone 2)."""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from urllib.response import addinfourl
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_isolation import BASE_PACKAGES, _kpsewhich_in_view, _view_fingerprint  # noqa: E402
from test_reproducibility import (  # noqa: E402
    _offline_tlnet,
    _write_fake_managed_runtime,
    _write_fake_snapshot,
)
from texmini import (  # noqa: E402
    _download,
    build,
    bundle,
    cli,
    lockfile,
    model,
    runtime,
    view,
)

SRC = Path(__file__).resolve().parents[1] / "src" / "texmini"
SNAPSHOT_ID = "tl-2026.08"
SYNTH_STY = "tex/latex/synthpkg/synthpkg.sty"
BIN_STY = "tex/latex/synthbin/synthbin.sty"
# chmod(0)/0o555 deny access only on POSIX and only to non-root users.
_MODE_BITS_ENFORCED = os.name != "nt" and not (hasattr(os, "geteuid") and os.geteuid() == 0)
# A 12-package mirror: two locked non-baseline packages (one with per-platform
# binary companions), a newer copy of a baseline package, and filler.
MIRROR_PACKAGES = {
    "synthpkg": (7, {SYNTH_STY: b"% synthpkg r7\n"}),
    "synthbin": (3, {BIN_STY: b"% synthbin r3\n"}),
    "synthbin.universal-darwin": (3, {"scripts/synthbin/darwin.txt": b"darwin\n"}),
    "synthbin.x86_64-linux": (3, {"scripts/synthbin/linux.txt": b"linux\n"}),
    "geometry": (99999, {"tex/latex/geometry/geometry.sty": b"% newer\n"}),
    **{
        f"filler{index}": (index, {f"tex/latex/filler{index}/filler{index}.sty": b"% f\n"})
        for index in range(1, 8)
    },
}
LOCKED = [("geometry", 54080), ("latex", 79618), ("synthbin", 3), ("synthpkg", 7)]
NETWORK_BLOCKERS = (
    "urllib.request.urlopen",
    "socket.socket.connect",
    "socket.create_connection",
    "socket.getaddrinfo",
)


def _fake_asset(directory: Path, root_name: str, archs: str, baseline_packages=BASE_PACKAGES) -> bytes:
    """A TinyTeX-shaped tar.xz whose database records ``archs``."""
    stage = directory / f"stage-{root_name}-{archs}"
    root = stage / root_name
    _write_fake_managed_runtime(root, packages=baseline_packages, baseline=False)
    tlpdb = root / "tlpkg" / "texlive.tlpdb"
    tlpdb.write_text(
        tlpdb.read_text(encoding="utf-8").replace(
            "name 00texlive.installation\ncategory TLCore\n",
            "name 00texlive.installation\ncategory TLCore\n"
            f"depend setting_available_architectures:{archs}\n",
        ),
        encoding="utf-8",
    )
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:xz") as archive:
        for path in sorted(stage.rglob("*")):
            info = archive.gettarinfo(str(path), path.relative_to(stage).as_posix())
            info.mtime = 0
            if path.is_file():
                with path.open("rb") as handle:
                    archive.addfile(info, handle)
            else:
                archive.addfile(info)
    return payload.getvalue()


def _block_network(stack: ExitStack) -> list[str]:
    calls: list[str] = []

    def blocked(name):
        def fail(*_args, **_kwargs):
            calls.append(name)
            raise AssertionError(f"network access attempted: {name}")

        return fail

    for target in NETWORK_BLOCKERS:
        stack.enter_context(patch(target, side_effect=blocked(target)))
    return calls


class _World:
    """A fake snapshot mirror, pinned TinyTeX assets, and a project."""

    def __init__(
        self,
        base: Path,
        linux_baseline=BASE_PACKAGES,
        *,
        mirror=MIRROR_PACKAGES,
        darwin_archs: str = "universal-darwin",
        linux_archs: str = "x86_64-linux",
    ) -> None:
        self.base = base
        self.tlnet = base / "mirror" / "tlnet"
        self.tlpdb_sha256 = _write_fake_snapshot(self.tlnet, mirror)
        assets_dir = base / "asset-src"
        assets_dir.mkdir()
        real = runtime.load_runtime_manifest()
        darwin = _fake_asset(assets_dir, "TinyTeX", darwin_archs)
        linux = _fake_asset(assets_dir, ".TinyTeX", linux_archs, linux_baseline)
        self.asset_bytes = {
            real.assets["darwin"].filename: darwin,
            real.assets["linux-x86_64"].filename: linux,
        }
        assets = dict(real.assets)
        assets["darwin"] = runtime.RuntimeAsset(
            real.assets["darwin"].filename, hashlib.sha256(darwin).hexdigest(), "tar.xz"
        )
        assets["linux-x86_64"] = runtime.RuntimeAsset(
            real.assets["linux-x86_64"].filename, hashlib.sha256(linux).hexdigest(), "tar.xz"
        )
        self.manifest = dataclasses.replace(
            real, assets=MappingProxyType(assets), tlpdb_sha256=self.tlpdb_sha256
        )
        self.asset_downloads: list[str] = []
        self.project = base / "paper"
        self.project.mkdir()
        (self.project / "main.tex").write_text(
            "\\documentclass{article}\n\\usepackage{synthpkg}\n\\usepackage{synthbin}\n"
            "\\begin{document}x\\end{document}\n",
            encoding="utf-8",
        )
        self.write_lock()

    def write_lock(self, order=None) -> None:
        packages = [{"name": n, "revision": r} for n, r in (order or LOCKED)]
        (self.project / "texmini.lock").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "texmini_version": "0.7.0",
                    "snapshot_id": SNAPSHOT_ID,
                    "repository": "http://127.0.0.1/tlnet",
                    "tlpdb_sha256": self.tlpdb_sha256,
                    "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
                    "engine": "pdflatex",
                    "shell_escape": False,
                    "packages": packages,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def _copy_asset(self, manifest, asset, destination, reporter):
        self.asset_downloads.append(asset.filename)
        data = self.asset_bytes[asset.filename]
        if hashlib.sha256(data).hexdigest() != asset.sha256:
            raise model.IntegrityError(f"Error: SHA-256 integrity check failed for {asset.filename}.")
        Path(destination).write_bytes(data)

    def context(self, home: str, *, online: bool) -> tuple[ExitStack, SimpleNamespace]:
        root = self.base / home / SNAPSHOT_ID / "TinyTeX"
        stack = ExitStack()
        env = {"TEXMINI_TINYTEX_ROOT": str(root), "TEXMINI_ALLOW_LOCAL_HTTP": "1"}
        stack.enter_context(patch.dict(os.environ, env))
        for name in ("TEXMINI_STATE_DIR", "TEXMINI_REPOSITORY", "TEXMINI_OFFLINE", "TEXMINI_LINK_MODE"):
            os.environ.pop(name, None)
        for target in ("texmini.runtime.load_runtime_manifest", "texmini.build.load_runtime_manifest"):
            stack.enter_context(patch(target, return_value=self.manifest))
        for target in ("texmini.runtime.tinytex_platform_key", "texmini.build.tinytex_platform_key"):
            stack.enter_context(patch(target, return_value="darwin"))
        stack.enter_context(patch("texmini.runtime.check_runtime_prerequisites"))
        info = SimpleNamespace(root=root, state=root.parent, network_calls=[], mirror=None)
        if online:
            info.mirror = stack.enter_context(_offline_tlnet(self.tlnet.parent))
            stack.enter_context(
                patch("texmini.runtime._download_runtime_asset", side_effect=self._copy_asset)
            )
        else:
            info.network_calls = _block_network(stack)
        return stack, info

    def build(self, **flags):
        compiled: list[Path] = []

        def fake_compile(_engine, _args, compile_root, **_kwargs):
            compiled.append(Path(compile_root))
            (self.project / "main.pdf").write_bytes(_view_fingerprint(Path(compile_root)))
            (self.project / "main.log").write_text("Output written on main.pdf.\n", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="")

        previous = Path.cwd()
        try:
            os.chdir(self.project)
            with (
                patch("texmini.runtime.run_command", side_effect=AssertionError("no tlmgr")),
                patch("texmini.build.install_tinytex_packages", side_effect=AssertionError("no install")),
                patch("texmini.build.missing_tinytex_source_files", side_effect=_kpsewhich_in_view),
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
                    locked=True, reproducible=True, **flags,
                )
        finally:
            os.chdir(previous)
        pdf = self.project / "main.pdf"
        digest = hashlib.sha256(pdf.read_bytes()).hexdigest() if compiled and pdf.exists() else None
        return outcome, compiled, digest

    def make_bundle(self, output: Path, **options) -> bundle.BundleResult:
        with redirect_stdout(io.StringIO()):
            return bundle.create_bundle(self.project / "main.tex", output, **options)


def _tar_names(path: Path) -> list[str]:
    with tarfile.open(path, "r:") as archive:
        return [member.name for member in archive.getmembers() if member.isfile()]


def _read_tar(path: Path) -> dict[str, bytes]:
    with tarfile.open(path, "r:") as archive:
        return {
            member.name: archive.extractfile(member).read()
            for member in archive.getmembers()
            if member.isfile()
        }


def _write_tar(path: Path, members: dict[str, bytes], extra=()) -> None:
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as archive:
        for name, data in sorted(members.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for info, data in extra:
            archive.addfile(info, io.BytesIO(data) if data is not None else None)


def _reindex(members: dict[str, bytes], changed: dict[str, bytes]) -> dict[str, bytes]:
    """Apply changes and forge a consistent bundle.json, as an attacker would."""
    members = {**members, **changed}
    index = json.loads(members["bundle.json"])
    listed = {item["path"]: item for item in index["members"]}
    for name, data in changed.items():
        entry = listed.setdefault(name, {"path": name, "kind": "container"})
        entry.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        if "sha512" in entry:
            entry["sha512"] = hashlib.sha512(data).hexdigest()
    index["members"] = sorted(listed.values(), key=lambda item: item["path"])
    members["bundle.json"] = json.dumps(index).encode()
    return members


def _flip(data: bytes, offset: int = -100) -> bytes:
    buffer = bytearray(data)
    buffer[offset] ^= 0x01
    return bytes(buffer)


class MinimalClosureTest(unittest.TestCase):
    """Gate 1: a bundle holds only the locked non-baseline closure, deterministically."""

    def test_bundle_contains_only_locked_non_baseline_packages_and_is_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            world = _World(base)
            stack, info = world.context("online", online=True)
            with stack:
                outcome, compiled, _ = world.build()
                self.assertEqual(outcome.returncode, 0, outcome)
                before_bundle = len(info.mirror.requests)
                first = world.make_bundle(base / "out-1" / "paper.tar")
                requests_after_first = list(info.mirror.requests)

                expected = [
                    "bundle.json",
                    "texmini.lock",
                    "tlnet/archive/synthbin.tar.xz",
                    "tlnet/archive/synthbin.universal-darwin.tar.xz",
                    "tlnet/archive/synthpkg.tar.xz",
                    "tlnet/tlpkg/texlive.tlpdb.xz",
                ]
                self.assertEqual(sorted(_tar_names(first.output)), expected)
                # Baseline packages (geometry, latex) and the other nine mirror
                # packages are never fetched.
                self.assertEqual(
                    sorted({r for r in requests_after_first if "/archive/" in r}),
                    sorted({r for r in requests_after_first[before_bundle:] if "/archive/" in r}),
                )
                fetched = [r for r in requests_after_first[before_bundle:] if "/archive/" in r]
                self.assertEqual(
                    sorted(fetched),
                    [
                        "/tlnet/archive/synthbin.tar.xz",
                        "/tlnet/archive/synthbin.universal-darwin.tar.xz",
                        "/tlnet/archive/synthpkg.tar.xz",
                    ],
                )
                index = first.index
                self.assertEqual(index["platforms"]["darwin"]["packages"], ["synthbin", "synthpkg"])
                self.assertEqual(index["tlpdb_sha256"], world.tlpdb_sha256)
                self.assertFalse(index["runtime_included"])

                # Second run: shuffled lockfile order, different umask and TZ,
                # different output directory, fed only from the verified cache.
                world.write_lock(order=list(reversed(LOCKED)))
                previous_umask = os.umask(0o077)
                try:
                    with patch.dict(os.environ, {"TZ": "Pacific/Kiritimati"}):
                        second = world.make_bundle(base / "elsewhere" / "deep" / "paper.tar")
                finally:
                    os.umask(previous_umask)
                self.assertEqual(info.mirror.requests, requests_after_first)
                self.assertEqual(first.sha256, second.sha256)
                self.assertEqual(first.output.read_bytes(), second.output.read_bytes())
                self.assertEqual(
                    hashlib.sha256(first.output.read_bytes()).hexdigest(), first.sha256
                )

                # Directory form carries the identical index and members.
                as_dir = world.make_bundle(base / "out-dir")
                self.assertEqual(as_dir.format, "directory")
                packed = _read_tar(first.output)
                for name, data in packed.items():
                    self.assertEqual((as_dir.output / name).read_bytes(), data, name)

                with tarfile.open(first.output, "r:") as archive:
                    for member in archive.getmembers():
                        self.assertEqual(
                            (member.mtime, member.uid, member.gid, member.uname, member.gname),
                            (bundle.BUNDLE_MTIME, 0, 0, "", ""),
                        )
                        self.assertEqual(member.mode, 0o755 if member.isdir() else 0o644)

    def test_platform_sets_come_from_each_platforms_own_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            # Linux's TinyTeX baseline already provides synthpkg r7.
            linux = {**BASE_PACKAGES, "synthpkg": (7, ["texmf-dist/" + SYNTH_STY])}
            world = _World(base, linux_baseline=linux)
            stack, info = world.context("online", online=True)
            with stack:
                self.assertEqual(world.build()[0].returncode, 0)
                result = world.make_bundle(
                    base / "all.tar", platforms=["darwin", "linux-x86_64"]
                )
                platforms = result.index["platforms"]
                self.assertEqual(platforms["darwin"]["packages"], ["synthbin", "synthpkg"])
                self.assertEqual(platforms["linux-x86_64"]["packages"], ["synthbin"])
                self.assertEqual(
                    platforms["linux-x86_64"]["containers"],
                    ["synthbin", "synthbin.x86_64-linux"],
                )
                self.assertEqual(
                    sorted(n for n in _tar_names(result.output) if "/archive/" in n),
                    [
                        "tlnet/archive/synthbin.tar.xz",
                        "tlnet/archive/synthbin.universal-darwin.tar.xz",
                        "tlnet/archive/synthbin.x86_64-linux.tar.xz",
                        "tlnet/archive/synthpkg.tar.xz",
                    ],
                )
                # Linux's baseline was read from its own verified archive.
                self.assertIn(world.manifest.assets["linux-x86_64"].filename, world.asset_downloads)

    @unittest.skipIf(sys.platform == "win32", "the Windows archive is readable on Windows")
    def test_windows_baseline_cannot_be_read_off_windows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            world = _World(base)
            stack, _ = world.context("online", online=True)
            with stack:
                self.assertEqual(world.build()[0].returncode, 0)
                windows = world.manifest.assets["windows-x86_64"]
                world.asset_bytes[windows.filename] = b"MZ fake sfx"
                assets = dict(world.manifest.assets)
                assets["windows-x86_64"] = runtime.RuntimeAsset(
                    windows.filename, hashlib.sha256(b"MZ fake sfx").hexdigest(), "windows-sfx"
                )
                world.manifest = dataclasses.replace(world.manifest, assets=MappingProxyType(assets))
                with patch("texmini.runtime.load_runtime_manifest", return_value=world.manifest):
                    with self.assertRaisesRegex(model.TexMiniError, "7-Zip self-extracting"):
                        world.make_bundle(base / "w.tar", platforms=["windows-x86_64"])
                self.assertFalse((base / "w.tar").exists())


class AirGappedBuildTest(unittest.TestCase):
    """Gate 2: build from the bundle into a fresh runtime with the network blocked."""

    def test_bundle_build_matches_online_build_with_network_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            world = _World(base)
            stack, _ = world.context("online", online=True)
            with stack:
                online, compiled, online_pdf = world.build()
                self.assertEqual(online.returncode, 0, online)
                tar = world.make_bundle(base / "paper.tar", include_runtime=True)
                as_dir = world.make_bundle(base / "paper-dir", include_runtime=True)
            self.assertIn("tinytex/" + world.manifest.assets["darwin"].filename, _tar_names(tar.output))

            for label, path in (("tar", tar.output), ("directory", as_dir.output)):
                with self.subTest(form=label):
                    stack, info = world.context(f"fresh-{label}", online=False)
                    with stack:
                        self.assertFalse(info.root.exists())
                        outcome, compiled, pdf = world.build(bundle=path)
                        self.assertEqual(outcome.returncode, 0, outcome)
                        self.assertEqual(info.network_calls, [])
                        self.assertEqual(pdf, online_pdf)
                        self.assertEqual(outcome.runtime_view, online.runtime_view)
                        self.assertTrue(info.root.is_dir())
                        self.assertNotIn("TEXMINI_OFFLINE", os.environ)
                        # The same bundle again, now from the populated store.
                        again = world.build(bundle=path)
                        self.assertEqual(again[2], online_pdf)

    def test_offline_without_runtime_fails_before_creating_anything(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            world = _World(base)
            stack, _ = world.context("online", online=True)
            with stack:
                self.assertEqual(world.build()[0].returncode, 0)
                small = world.make_bundle(base / "small.tar")
            for flags in ({"offline": True}, {"bundle": small.output}):
                with self.subTest(flags=list(flags)):
                    stack, info = world.context("fresh", online=False)
                    with stack:
                        outcome, compiled, _ = world.build(**flags)
                    self.assertEqual(outcome.failure_kind, model.FailureKind.DISABLED)
                    self.assertIn("No TinyTeX runtime", outcome.primary_error.message)
                    self.assertIn("--include-runtime", outcome.primary_error.message)
                    self.assertEqual(compiled, [])
                    self.assertFalse(info.state.exists())

    def test_offline_with_warm_store_and_missing_members(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            world = _World(base)
            stack, _ = world.context("online", online=True)
            with stack:
                online = world.build()
                self.assertEqual(online[0].returncode, 0)
                full = world.make_bundle(base / "full.tar", include_runtime=True)
            # Warm machine: --offline alone needs nothing from the network.
            stack, info = world.context("online", online=False)
            with stack:
                outcome, _, pdf = world.build(offline=True)
            self.assertEqual(outcome.returncode, 0, outcome)
            self.assertEqual(pdf, online[2])
            self.assertEqual(info.network_calls, [])

            # A bundle without the darwin companion cannot satisfy this platform.
            members = _read_tar(full.output)
            del members["tlnet/archive/synthbin.universal-darwin.tar.xz"]
            index = json.loads(members["bundle.json"])
            index["members"] = [
                m for m in index["members"] if m["path"] != "tlnet/archive/synthbin.universal-darwin.tar.xz"
            ]
            members["bundle.json"] = json.dumps(index).encode()
            partial = base / "partial.tar"
            _write_tar(partial, members)
            stack, info = world.context("fresh", online=False)
            with stack:
                outcome, compiled, _ = world.build(bundle=partial)
            self.assertEqual(outcome.failure_kind, model.FailureKind.DISABLED, outcome)
            self.assertIn(
                "tlnet/archive/synthbin.universal-darwin.tar.xz", outcome.primary_error.message
            )
            self.assertEqual(compiled, [])
            self.assertEqual(info.network_calls, [])

    def test_no_install_may_populate_store_from_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            world = _World(base)
            stack, _ = world.context("online", online=True)
            with stack:
                online = world.build()
                full = world.make_bundle(base / "full.tar", include_runtime=True)
            stack, info = world.context("fresh", online=False)
            with stack:
                previous = Path.cwd()
                compiled: list[Path] = []
                try:
                    os.chdir(world.project)

                    def fake_compile(_engine, _args, root, **_kwargs):
                        compiled.append(Path(root))
                        (world.project / "main.pdf").write_bytes(_view_fingerprint(Path(root)))
                        return SimpleNamespace(returncode=0, stdout="")

                    with (
                        patch("texmini.build.missing_tinytex_source_files", side_effect=_kpsewhich_in_view),
                        patch("texmini.build.resolve_build_layout", return_value=build.default_build_layout("main.tex")),
                        patch("texmini.build.runtime_supports_layout_hook", return_value=False),
                        patch("texmini.build.run_tinytex_compile", side_effect=fake_compile),
                        redirect_stdout(io.StringIO()),
                    ):
                        outcome = build.run_tinytex_backend(
                            "pdflatex", False, False, "main.tex", ["main.tex"],
                            locked=True, reproducible=True, bundle=full.output,
                        )
                finally:
                    os.chdir(previous)
            self.assertEqual(outcome.returncode, 0, outcome)
            self.assertEqual(
                hashlib.sha256((world.project / "main.pdf").read_bytes()).hexdigest(), online[2]
            )


class TamperRejectionTest(unittest.TestCase):
    """Gate 3: any altered member fails integrity verification before use."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._directory = tempfile.TemporaryDirectory()
        cls.base = Path(cls._directory.name)
        cls.world = _World(cls.base)
        stack, _ = cls.world.context("online", online=True)
        with stack:
            cls.world.build()
            cls.good = cls.world.make_bundle(cls.base / "good.tar", include_runtime=True).output
        cls.members = _read_tar(cls.good)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._directory.cleanup()

    def _cases(self):
        container = "tlnet/archive/synthpkg.tar.xz"
        tlpdb = "tlnet/tlpkg/texlive.tlpdb.xz"
        asset = "tinytex/" + self.world.manifest.assets["darwin"].filename
        members = self.members
        index = json.loads(members["bundle.json"])

        def edited_index(**changes):
            return {**members, "bundle.json": json.dumps({**index, **changes}).encode()}

        def link(name, target, kind=tarfile.SYMTYPE):
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = target
            return info, None

        def regular(name, data=b"x"):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            return info, data

        rogue = _container_payload("evil", {"tex/latex/evil/evil.sty": b"% evil\n"})
        return {
            "container byte flip": ({**members, container: _flip(members[container])}, (), container),
            "container flip with forged index": (
                _reindex(members, {container: _flip(members[container])}), (), container,
            ),
            "tlpdb byte flip": ({**members, tlpdb: _flip(members[tlpdb])}, (), tlpdb),
            "tlpdb flip with forged index": (
                _reindex(members, {tlpdb: _flip(members[tlpdb])}), (), tlpdb,
            ),
            "runtime asset byte flip": ({**members, asset: _flip(members[asset])}, (), asset),
            "runtime asset flip with forged index": (
                _reindex(members, {asset: _flip(members[asset])}), (), asset,
            ),
            "index pins another database": (edited_index(tlpdb_sha256="0" * 64), (), "bundle.json"),
            "index names another snapshot": (edited_index(snapshot_id="tl-1999.01"), (), "bundle.json"),
            "index is not JSON": ({**members, "bundle.json": b"{not json"}, (), "bundle.json"),
            "unlisted extra member": ({**members, "notes.txt": b"hello"}, (), "notes.txt"),
            "rogue container with forged index": (
                _reindex(members, {"tlnet/archive/evil.tar.xz": rogue}), (), "tlnet/archive/evil.tar.xz",
            ),
            "missing listed member": (
                {k: v for k, v in members.items() if k != container}, (), container,
            ),
            "symbolic link member": (members, (link("tlnet/archive/link.tar.xz", "synthpkg.tar.xz"),), "link.tar.xz"),
            "hard link member": (members, (link("tlnet/archive/hard.tar.xz", "tlnet/archive/synthpkg.tar.xz", tarfile.LNKTYPE),), "hard.tar.xz"),
            "path traversal member": (members, (regular("../escape.txt"),), "../escape.txt"),
            "duplicate member": (members, (regular(container, b"shadow"),), container),
        }

    def test_tampered_bundles_fail_integrity_before_extraction_or_compilation(self) -> None:
        for label, (members, extra, named) in self._cases().items():
            with self.subTest(case=label):
                tampered = self.base / f"tampered-{re.sub(r'[^a-z]+', '-', label)}.tar"
                _write_tar(tampered, members, extra)
                stack, info = self.world.context(f"fresh-{tampered.stem}", online=False)
                with stack, patch(
                    "texmini.view._extract_container", side_effect=AssertionError("extracted")
                ) as extract_container, patch(
                    "texmini.runtime._extract_tinytex_archive", side_effect=AssertionError("extracted")
                ) as extract_runtime:
                    outcome, compiled, _ = self.world.build(bundle=tampered)
                self.assertEqual(outcome.returncode, 1)
                self.assertEqual(outcome.failure_kind, model.FailureKind.INTEGRITY, outcome)
                self.assertIn(named, outcome.primary_error.message)
                self.assertEqual(compiled, [])
                extract_container.assert_not_called()
                extract_runtime.assert_not_called()
                self.assertEqual(info.network_calls, [])
                self.assertFalse(info.root.exists())
                self.assertFalse(info.state.exists(), "state created before verification")

    def test_cli_reports_integrity_failure_with_exit_1_and_no_traceback(self) -> None:
        container = "tlnet/archive/synthpkg.tar.xz"
        tampered = self.base / "cli-tampered.tar"
        _write_tar(tampered, _reindex(self.members, {container: _flip(self.members[container])}))
        stack, info = self.world.context("fresh-cli", online=False)
        stdout, stderr = io.StringIO(), io.StringIO()
        previous = Path.cwd()
        try:
            os.chdir(self.world.project)
            with stack, redirect_stdout(stdout), redirect_stderr(stderr), patch(
                "texmini.build.run_tinytex_compile", side_effect=AssertionError("compiled")
            ):
                code = cli.main(["--locked", "--reproducible", "--bundle", str(tampered), "main.tex"])
        finally:
            os.chdir(previous)
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertIn(container, stderr.getvalue())
        self.assertIn("Integrity verification failed", stderr.getvalue())
        self.assertFalse(info.root.exists())


def _container_payload(name: str, files: dict[str, bytes]) -> bytes:
    from test_reproducibility import _container

    return _container(name, files)


class OfflineChokepointTest(unittest.TestCase):
    def test_download_refuses_when_offline_and_helper_exits_1(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"TEXMINI_OFFLINE": "1"}
        ), patch("urllib.request.urlopen", side_effect=AssertionError("network")) as urlopen:
            with self.assertRaises(model.OfflineError):
                _download.download("https://example.test/x", Path(directory) / "x")
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(
                    _download.main([str(Path(directory) / "y"), "https://example.test/y"]), 1
                )
            self.assertIn("offline", stderr.getvalue())
            urlopen.assert_not_called()

    def test_checksum_failures_are_integrity_errors(self) -> None:
        payload = b"served bytes\n"
        good256 = hashlib.sha256(payload).hexdigest()
        good512 = hashlib.sha512(payload).hexdigest()

        def serve(request, timeout):
            return addinfourl(io.BytesIO(payload), {}, request.full_url, 200)

        cases = {
            "sha256 mismatch": ({"expected_sha256": "0" * 64}, "SHA-256"),
            "sha512 mismatch": ({"expected_sha256": good256, "expected_sha512": "0" * 128}, "SHA-512"),
            "sha512-only mismatch": ({"expected_sha512": "f" * 128}, "SHA-512"),
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}
        ), patch("urllib.request.urlopen", side_effect=serve) as urlopen:
            os.environ.pop("TEXMINI_OFFLINE", None)
            for label, (expected, algorithm) in cases.items():
                with self.subTest(case=label):
                    target = Path(directory) / f"{label.replace(' ', '-')}.bin"
                    calls = urlopen.call_count
                    with self.assertRaisesRegex(model.IntegrityError, algorithm):
                        _download.download("http://127.0.0.1/x.bin", target, **expected)
                    # Integrity failures are final: no retry, no output, no temporary.
                    self.assertEqual(urlopen.call_count, calls + 1)
                    self.assertFalse(target.exists())
                    self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), [])
            target = Path(directory) / "ok.bin"
            _download.download(
                "http://127.0.0.1/x.bin", target, expected_sha256=good256, expected_sha512=good512
            )
            self.assertEqual(target.read_bytes(), payload)

    def test_network_access_exists_only_in_the_download_module(self) -> None:
        """AST check: no module but _download.py imports or names a network API."""
        banned_modules = {
            "socket", "ssl", "http", "http.client", "urllib.request", "urllib.error",
            "ftplib", "smtplib", "telnetlib", "xmlrpc.client", "asyncio",
            "requests", "httpx", "aiohttp", "urllib3",
        }
        banned_names = {
            "urlopen", "urlretrieve", "build_opener", "create_connection",
            "getaddrinfo", "HTTPConnection", "HTTPSConnection",
        }

        def banned(module: str) -> bool:
            return any(module == name or module.startswith(name + ".") for name in banned_modules)

        def dotted(node) -> str | None:
            parts = []
            while isinstance(node, ast.Attribute):
                parts.append(node.attr)
                node = node.value
            if isinstance(node, ast.Name):
                parts.append(node.id)
                return ".".join(reversed(parts))
            return None

        offenders: list[str] = []
        sources = sorted(SRC.rglob("*.py"))
        self.assertIn(SRC / "_download.py", sources)
        for path in sources:
            if path.name == "_download.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            where = path.relative_to(SRC).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    offenders += [f"{where}: import {a.name}" for a in node.names if banned(a.name) or a.name == "urllib"]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    if banned(node.module):
                        offenders.append(f"{where}: from {node.module} import ...")
                    for alias in node.names:
                        if banned(f"{node.module}.{alias.name}") or alias.name in banned_names:
                            offenders.append(f"{where}: from {node.module} import {alias.name}")
                elif isinstance(node, ast.Attribute):
                    name = dotted(node)
                    if node.attr in banned_names or (name and banned(name)):
                        offenders.append(f"{where}: {name or node.attr}")
                elif isinstance(node, ast.Name) and node.id in banned_names:
                    offenders.append(f"{where}: {node.id}")
                elif isinstance(node, ast.Call) and dotted(node.func) in {
                    "__import__", "importlib.import_module", "import_module"
                }:
                    for argument in node.args[:1]:
                        if not isinstance(argument, ast.Constant) or banned(str(argument.value)):
                            offenders.append(f"{where}: dynamic import {ast.unparse(argument)}")
        self.assertEqual(offenders, [])

    def test_offline_scope_restores_environment(self) -> None:
        variable = _download.OFFLINE_ENVIRONMENT_VARIABLE
        for previous in (None, "0", "1", ""):
            with self.subTest(previous=previous), patch.dict(os.environ, {}, clear=False):
                if previous is None:
                    os.environ.pop(variable, None)
                else:
                    os.environ[variable] = previous
                with build.offline_scope(True):
                    self.assertTrue(_download.offline_enabled())
                self.assertEqual(os.environ.get(variable), previous)
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    with build.offline_scope(True):
                        self.assertEqual(os.environ[variable], "1")
                        raise RuntimeError("boom")
                self.assertEqual(os.environ.get(variable), previous)
                with build.offline_scope(False):
                    self.assertEqual(os.environ.get(variable), previous)
                self.assertEqual(os.environ.get(variable), previous)

    def test_cli_flags_require_locked(self) -> None:
        for argv in (["--offline", "main.tex"], ["--bundle", "b.tar", "main.tex"], ["--lock", "--bundle=b.tar", "main.tex"]):
            with self.subTest(argv=argv):
                with self.assertRaisesRegex(model.TexMiniError, "requires --locked"):
                    cli.parse_args(argv)
        config = cli.parse_args(["--locked", "--bundle=b.tar", "main.tex"])
        self.assertTrue(config.offline)
        self.assertEqual(config.bundle, "b.tar")
        self.assertNotIn("--bundle=b.tar", config.latexmk_args)
        self.assertEqual(cli.parse_args(["--locked", "--offline", "main.tex"]).bundle, None)
        with self.assertRaisesRegex(model.TexMiniError, "requires a bundle path"):
            cli.parse_args(["--locked", "--bundle"])


class BundleCliTest(unittest.TestCase):
    def test_bundle_subcommand_json_and_argument_errors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            world = _World(base)
            stack, _ = world.context("online", online=True)
            with stack:
                self.assertEqual(world.build()[0].returncode, 0)
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    code = cli.main(["bundle", "--json", str(world.project / "main.tex"), "-o", str(base / "c.tar")])
                self.assertEqual(code, 0)
                summary = json.loads(out.getvalue())
                self.assertEqual(summary["format"], "tar")
                self.assertEqual(summary["sha256"], hashlib.sha256((base / "c.tar").read_bytes()).hexdigest())
                self.assertEqual(summary["bundle"]["snapshot_id"], SNAPSHOT_ID)
                errors = io.StringIO()
                with redirect_stderr(errors), redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(["bundle", "main.tex", "--platform", "darwin", "--all-platforms"]), 1)
                    self.assertEqual(cli.main(["bundle", "--bogus", "main.tex"]), 1)
                    self.assertEqual(cli.main(["bundle", str(world.project / "main.tex"), "--platform", "beos"]), 1)
                self.assertNotIn("Traceback", errors.getvalue())
                self.assertIn("Unknown platform beos", errors.getvalue())


class DownloadCacheLifecycleTest(unittest.TestCase):
    def test_prune_and_clean_delete_only_digest_named_cache_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            view.ensure_state_dir_writable(state)
            archives, assets = state / "archives", state / "assets"
            archives.mkdir()
            assets.mkdir()
            container = archives / f"{'a' * 128}.tar.xz"
            asset = assets / f"{'b' * 64}-TinyTeX-1-darwin-v2026.08.tar.xz"
            keep = [archives / "notes.txt", assets / "TinyTeX-1-darwin.tar.xz"]
            for path in (container, asset, *keep):
                path.write_bytes(b"x")
            old = os.path.getmtime(container) - 40 * 86400
            os.utime(container, (old, old))
            counts = view.prune_cache([state], 30)
            self.assertEqual(counts["cache"], 1)
            self.assertFalse(container.exists())
            self.assertTrue(asset.exists())
            counts = view.clean_cache([state])
            self.assertEqual(counts["cache"], 1)
            self.assertFalse(asset.exists())
            self.assertTrue(all(path.exists() for path in keep))
            # Unmarked directories are never touched.
            stranger = Path(directory) / "stranger"
            (stranger / "archives").mkdir(parents=True)
            foreign = stranger / "archives" / f"{'c' * 128}.tar.xz"
            foreign.write_bytes(b"x")
            self.assertEqual(view.clean_cache([stranger])["skipped"], 1)
            self.assertTrue(foreign.exists())


    def test_prune_removes_stale_bundle_and_download_temporaries_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            view.ensure_state_dir_writable(state)
            outside = Path(directory) / "outside.txt"
            outside.write_bytes(b"keep")
            old = os.path.getmtime(outside) - 3 * 86400
            stale, fresh, kept = [], [], []
            for sub in ("tlpdb", "archives", "assets"):
                (state / sub).mkdir(exist_ok=True)
                for prefix in (".texmini-bundle-", ".texmini-download-"):
                    path = state / sub / f"{prefix}{sub}"
                    path.write_bytes(b"partial")
                    os.utime(path, (old, old))
                    stale.append(path)
                    recent = state / sub / f"{prefix}recent"
                    recent.write_bytes(b"in progress")
                    fresh.append(recent)
                link = state / sub / ".texmini-bundle-link"
                link.symlink_to(outside)
                if os.utime in os.supports_follow_symlinks:  # not on Windows
                    os.utime(link, (old, old), follow_symlinks=False)
                named_dir = state / sub / ".texmini-bundle-dir"
                named_dir.mkdir()
                os.utime(named_dir, (old, old))
                kept += [link, named_dir]
            counts = view.prune_cache([state], 30)
            self.assertEqual(counts["temporary"], len(stale))
            self.assertFalse(any(path.exists() for path in stale))
            self.assertTrue(all(path.exists() for path in fresh))
            self.assertTrue(all(path.is_symlink() or path.is_dir() for path in kept))
            self.assertEqual(outside.read_bytes(), b"keep")
            stranger = Path(directory) / "stranger" / "tlpdb"
            stranger.mkdir(parents=True)
            foreign = stranger / ".texmini-bundle-x"
            foreign.write_bytes(b"x")
            os.utime(foreign, (old, old))
            self.assertEqual(view.prune_cache([stranger.parent], 30)["skipped"], 1)
            self.assertTrue(foreign.exists())


def _no_temporaries(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.name.startswith("."))


class BundleReaderHardeningTest(unittest.TestCase):
    """Review follow-up: reads are TOCTOU-safe and never raise raw OS errors."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._directory = tempfile.TemporaryDirectory()
        cls.base = Path(cls._directory.name)
        cls.world = _World(cls.base)
        stack, _ = cls.world.context("online", online=True)
        with stack:
            cls.world.build()
            cls.good = cls.world.make_bundle(cls.base / "good.tar").output
            cls.good_dir = cls.world.make_bundle(cls.base / "good-dir").output
        cls.members = _read_tar(cls.good)
        with patch.dict(os.environ, {"TEXMINI_ALLOW_LOCAL_HTTP": "1"}):
            cls.lock = lockfile.load_lockfile(cls.world.project / "texmini.lock")

    @classmethod
    def tearDownClass(cls) -> None:
        for path in cls.base.rglob("*"):
            if not path.is_symlink():
                try:
                    path.chmod(0o700 if path.is_dir() else 0o600)
                except OSError:
                    pass
        cls._directory.cleanup()

    def _verify(self, path: Path):
        with bundle.BundleSource.open(path) as source:
            return bundle.verify_bundle(source, self.lock, self.world.manifest)

    def _copy_dir(self, label: str) -> Path:
        target = self.base / f"dir-{label}"
        shutil.copytree(self.good_dir, target)
        return target

    def test_good_bundles_verify(self) -> None:
        self.assertIn("tlnet/archive/synthpkg.tar.xz", self._verify(self.good).source.names)
        self.assertIn("tlnet/archive/synthpkg.tar.xz", self._verify(self.good_dir).source.names)

    def test_directory_form_rejects_links_special_and_unreadable_members(self) -> None:
        container = "tlnet/archive/synthpkg.tar.xz"
        outside = self.base / "outside.tar.xz"
        outside.write_bytes(self.members[container])

        def symlinked_member(root: Path) -> None:
            (root / container).unlink()
            (root / container).symlink_to(outside)

        def symlinked_directory(root: Path) -> None:
            moved = self.base / f"moved-{root.name}"
            (root / "tlnet" / "archive").rename(moved)
            (root / "tlnet" / "archive").symlink_to(moved, target_is_directory=True)

        def fifo_member(root: Path) -> None:
            (root / container).unlink()
            os.mkfifo(root / container)

        def unreadable_member(root: Path) -> None:
            (root / container).chmod(0)

        cases = {
            "symlink": (symlinked_member, container),
            "symlinked-directory": (symlinked_directory, "tlnet/archive"),
            "unreadable": (unreadable_member, container),
        }
        if hasattr(os, "mkfifo"):
            cases["fifo"] = (fifo_member, container)
        for label, (tamper, named) in cases.items():
            with self.subTest(case=label):
                if label == "unreadable" and not _MODE_BITS_ENFORCED:
                    self.skipTest("mode-000 files stay readable (root, or Windows)")
                root = self._copy_dir(label)
                tamper(root)
                with self.assertRaises(model.IntegrityError) as caught:
                    self._verify(root)
                self.assertIn(named, str(caught.exception))
        # Through a build, the unreadable member is an integrity failure (exit 1).
        if _MODE_BITS_ENFORCED:
            root = self._copy_dir("unreadable-build")
            (root / container).chmod(0)
            stack, info = self.world.context("fresh-unreadable", online=False)
            with stack:
                outcome, compiled, _ = self.world.build(bundle=root)
            self.assertEqual(outcome.failure_kind, model.FailureKind.INTEGRITY, outcome)
            self.assertIn(container, outcome.primary_error.message)
            self.assertEqual(compiled, [])

    def test_directory_members_swapped_after_open_are_rejected_at_read(self) -> None:
        container = "tlnet/archive/synthpkg.tar.xz"
        swaps = {"symlink": lambda p: p.symlink_to(self.base / "good.tar")}
        if hasattr(os, "mkfifo"):
            swaps["fifo"] = os.mkfifo
        for label, make in swaps.items():
            with self.subTest(case=label):
                root = self._copy_dir(f"swap-{label}")
                with bundle.BundleSource.open(root) as source:
                    (root / container).unlink()
                    make(root / container)
                    with self.assertRaisesRegex(model.IntegrityError, re.escape(container)):
                        source.digest(container)

    @unittest.skipIf(os.name == "nt", "Windows cannot replace a file that is open")
    def test_tar_bundle_is_read_through_the_descriptor_opened_first(self) -> None:
        swapped = self.base / "swapped.tar"
        shutil.copyfile(self.good, swapped)
        container = "tlnet/archive/synthpkg.tar.xz"
        evil = self.base / "evil.tar"
        _write_tar(evil, _reindex(self.members, {container: _flip(self.members[container])}))
        with bundle.BundleSource.open(swapped) as source:
            os.replace(evil, swapped)
            verified = bundle.verify_bundle(source, self.lock, self.world.manifest)
            self.assertEqual(verified.source.read_bytes(container), self.members[container])
        with self.assertRaisesRegex(model.IntegrityError, re.escape(container)):
            self._verify(swapped)

    def test_tlpdb_is_hashed_once_and_decompressed_under_a_cap(self) -> None:
        tlpdb = "tlnet/tlpkg/texlive.tlpdb.xz"
        reads: list[str] = []
        original = bundle.BundleSource._chunks

        def counting(source, member):
            reads.append(member)
            return original(source, member)

        with patch.object(bundle.BundleSource, "_chunks", counting), patch(
            "lzma.decompress", side_effect=AssertionError("unbounded decompress")
        ):
            self._verify(self.good)
        self.assertEqual(reads.count(tlpdb), 1)
        compressed = len(self.members[tlpdb])
        with patch.object(bundle, "MAX_TLPDB_BYTES", compressed + 1):
            with self.assertRaisesRegex(model.IntegrityError, "decompresses to more than"):
                self._verify(self.good)
        with patch.object(bundle, "MAX_TLPDB_BYTES", compressed - 1):
            with self.assertRaisesRegex(model.IntegrityError, "over the"):
                self._verify(self.good)

    def test_wrong_typed_index_fields_are_integrity_failures(self) -> None:
        index = json.loads(self.members["bundle.json"])
        container = "tlnet/archive/synthpkg.tar.xz"

        def with_entry(**changes):
            members = [dict(item) for item in index["members"]]
            for item in members:
                if item["path"] == container:
                    item.update(changes)
            return {**index, "members": members}

        cases = {
            "schema as string": {**index, "schema_version": "1"},
            "members as object": {**index, "members": {container: {}}},
            "members as strings": {**index, "members": [container]},
            "path as number": {**index, "members": [{**index["members"][0], "path": 7}]},
            "path missing": {**index, "members": [{k: v for k, v in item.items() if k != "path"} for item in index["members"]]},
            "size as string": with_entry(size=str(len(self.members[container]))),
            "size as float": with_entry(size=float(len(self.members[container]))),
            "sha256 as list": with_entry(sha256=[hashlib.sha256(self.members[container]).hexdigest()]),
            "sha256 missing": with_entry(sha256=None),
            "duplicate entry": {**index, "members": index["members"] + [index["members"][0]]},
            "snapshot as list": {**index, "snapshot_id": [SNAPSHOT_ID]},
            "top level list": [index],
        }
        for label, document in cases.items():
            with self.subTest(case=label):
                tampered = self.base / f"typed-{re.sub(r'[^a-z]+', '-', label)}.tar"
                _write_tar(tampered, {**self.members, "bundle.json": json.dumps(document).encode()})
                with self.assertRaisesRegex(model.IntegrityError, "bundle.json|" + re.escape(container)):
                    self._verify(tampered)


class BundleOutputSafetyTest(unittest.TestCase):
    """Review follow-up: `texmini bundle` never clobbers or half-writes outputs."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._directory = tempfile.TemporaryDirectory()
        cls.base = Path(cls._directory.name)
        cls.world = _World(cls.base)
        cls.stack, _ = cls.world.context("online", online=True)
        cls.stack.__enter__()
        cls.world.build()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stack.__exit__(None, None, None)
        for path in cls.base.rglob("*"):
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o700)
        cls._directory.cleanup()

    def _out(self, name: str) -> Path:
        directory = self.base / name
        directory.mkdir()
        return directory

    def test_existing_outputs_are_refused_unless_they_are_bundles(self) -> None:
        out = self._out("refuse")
        precious = out / "precious.tar"
        precious.write_bytes(b"irreplaceable thesis draft")
        notes = out / "notes"
        notes.mkdir()
        (notes / "draft.txt").write_text("keep me", encoding="utf-8")
        a_dir = out / "named.tar"
        a_dir.mkdir()
        link = out / "link.tar"
        link.symlink_to(precious)
        for target in (precious, notes, a_dir, link):
            with self.subTest(target=target.name):
                with self.assertRaisesRegex(model.TexMiniError, "Remove it or choose another"):
                    self.world.make_bundle(target)
        self.assertEqual(precious.read_bytes(), b"irreplaceable thesis draft")
        self.assertEqual((notes / "draft.txt").read_text(encoding="utf-8"), "keep me")
        self.assertEqual(list(a_dir.iterdir()), [])
        self.assertTrue(link.is_symlink())
        self.assertEqual(_no_temporaries(out), [])

        # A previous texMini bundle (either form) may be replaced; an empty
        # directory may be filled.
        first = self.world.make_bundle(out / "paper.tar")
        again = self.world.make_bundle(out / "paper.tar")
        self.assertEqual(first.sha256, again.sha256)
        empty = out / "empty"
        empty.mkdir()
        self.world.make_bundle(empty)
        replaced = self.world.make_bundle(empty)
        self.assertEqual(replaced.format, "directory")
        self.assertTrue((empty / "bundle.json").is_file())
        self.assertEqual(_no_temporaries(out), [])

        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            code = cli.main(["bundle", str(self.world.project / "main.tex"), "-o", str(precious)])
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", errors.getvalue())
        self.assertIn("Remove it or choose another", errors.getvalue())
        self.assertEqual(precious.read_bytes(), b"irreplaceable thesis draft")

    def test_failed_bundle_leaves_no_partial_output(self) -> None:
        out = self._out("failures")
        checked: list[Path] = []
        original = bundle.verify_bundle

        def failing_verify(source, lock, manifest):
            checked.append(source.path)
            original(source, lock, manifest)
            raise model.IntegrityError("Error: simulated self-verification failure")

        for form in ("paper.tar", "paper-dir"):
            with self.subTest(form=form), patch.object(bundle, "verify_bundle", failing_verify):
                with self.assertRaisesRegex(model.IntegrityError, "simulated"):
                    self.world.make_bundle(out / form)
                self.assertFalse((out / form).exists())
        # Self-verification ran on the unpublished temporary, never the output.
        self.assertEqual(len(checked), 2)
        self.assertTrue(all(path.name.startswith(".paper") for path in checked))
        self.assertEqual(_no_temporaries(out), [])

        if _MODE_BITS_ENFORCED:
            locked_dir = out / "read-only"
            locked_dir.mkdir()
            locked_dir.chmod(0o555)
            try:
                for form in ("paper.tar", "paper-dir"):
                    with self.subTest(read_only=form):
                        with self.assertRaisesRegex(model.TexMiniError, "Could not write the bundle"):
                            self.world.make_bundle(locked_dir / form)
                        self.assertEqual(list(locked_dir.iterdir()), [])
            finally:
                locked_dir.chmod(0o755)

        blocker = out / "a-file"
        blocker.write_bytes(b"x")
        with self.assertRaisesRegex(model.TexMiniError, "Could not write the bundle"):
            self.world.make_bundle(blocker / "paper.tar")
        self.assertEqual(blocker.read_bytes(), b"x")

        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            code = cli.main(["bundle", str(self.world.project / "main.tex"), "-o", str(blocker / "x.tar")])
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", errors.getvalue())

    def test_long_member_names_use_ustar_prefix_or_fail_cleanly(self) -> None:
        out = self._out("names")
        payload = out / "payload"
        payload.write_bytes(b"data")
        # Over 100 bytes in total but a short final component: stored with the
        # ustar prefix field, deterministically.
        deep = "tlnet/archive/" + "/".join(["d" * 40] * 3) + "/pkg.tar.xz"
        self.assertGreater(len(deep), 100)
        first = bundle.write_deterministic_tar([(deep, payload)], out / "deep-1.tar")
        second = bundle.write_deterministic_tar([(deep, payload)], out / "deep-2.tar")
        self.assertEqual(first, second)
        self.assertEqual(_read_tar(out / "deep-1.tar"), {deep: b"data"})
        # A final component over 100 bytes cannot be stored in ustar.
        long_name = "tlnet/archive/" + "y" * 120 + ".tar.xz"
        with self.assertRaisesRegex(model.TexMiniError, "cannot be stored in a ustar archive"):
            bundle.write_deterministic_tar([(long_name, payload)], out / "long.tar")
        self.assertFalse((out / "long.tar").exists())
        self.assertEqual(_no_temporaries(out), [])


class BaselineArchitectureTest(unittest.TestCase):
    """Review follow-up: companions follow the baseline's recorded architectures."""

    def test_bundle_companions_match_what_the_build_requires(self) -> None:
        mirror = {
            **MIRROR_PACKAGES,
            "synthbin.x86_64-darwinlegacy": (3, {"scripts/synthbin/legacy.txt": b"legacy\n"}),
            "synthbin.aarch64-linux": (3, {"scripts/synthbin/arm.txt": b"arm\n"}),
        }
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            world = _World(
                base,
                mirror=mirror,
                darwin_archs="universal-darwin x86_64-darwinlegacy",
                linux_archs="x86_64-linux aarch64-linux",
            )
            stack, _ = world.context("online", online=True)
            with stack:
                self.assertEqual(world.build()[0].returncode, 0)
                result = world.make_bundle(
                    base / "b.tar", platforms=["darwin", "linux-x86_64"], include_runtime=True
                )
            platforms = result.index["platforms"]
            self.assertEqual(
                platforms["darwin"]["containers"],
                ["synthbin", "synthbin.universal-darwin", "synthbin.x86_64-darwinlegacy", "synthpkg"],
            )
            self.assertEqual(
                platforms["linux-x86_64"]["containers"],
                ["synthbin", "synthbin.aarch64-linux", "synthbin.x86_64-linux", "synthpkg"],
            )
            # The air-gapped build of the bundle accepts it as complete.
            stack, info = world.context("fresh", online=False)
            with stack:
                outcome, compiled, _ = world.build(bundle=result.output)
            self.assertEqual(outcome.returncode, 0, outcome)
            self.assertEqual(len(compiled), 1)
            self.assertEqual(info.network_calls, [])


class ArchitectureOnlyLockTest(unittest.TestCase):
    def test_platform_only_packages_are_never_locked(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "TinyTeX"
            _write_fake_managed_runtime(
                root, packages={"latex": (79618, ["texmf-dist/tex/latex/base/article.cls"])},
                baseline=False,
            )
            tlpdb = root / "tlpkg" / "texlive.tlpdb"
            gs_font = "tlpkg/tlgs/Resource/Font/NimbusSans-Regular"
            tlpdb.write_text(
                tlpdb.read_text(encoding="utf-8")
                + "\nname tlgs.windows\ncategory TLCore\nrevision 77973\n"
                f"binfiles arch=windows size=1\n {gs_font}\n"
                "\nname tlperl.windows\ncategory TLCore\nrevision 77973\n"
                "binfiles arch=windows size=1\n tlpkg/tlperl/bin/perl.exe\n",
                encoding="utf-8",
            )
            (root / gs_font).parent.mkdir(parents=True)
            (root / gs_font).write_bytes(b"font")
            project = Path(directory) / "paper"
            project.mkdir()
            (project / "main.fls").write_text(
                f"PWD {project}\nINPUT {root / 'texmf-dist/tex/latex/base/article.cls'}\n"
                f"INPUT {root / gs_font}\n",
                encoding="utf-8",
            )
            layout = model.BuildLayout(
                project / "main.tex", "main", project, project, project / "main.pdf", project / "main.log"
            )
            packages = lockfile.collect_project_packages(
                root, layout, "pdflatex",
                model.SourceRequirements((), (), ()), ["tlperl.windows"],
            )
            self.assertEqual([p.name for p in packages], ["latex"])


if __name__ == "__main__":
    unittest.main()
