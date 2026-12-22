"""Offline tests for container-engine support added in 0.7.2.

Apple ``container`` argv and detection, the declarative engine specs, image
preparation (Apple pull/presence, Docker classic store), Windows-host path
handling (pure functions over ``PureWindowsPath``; no global path patching),
the in-image platform self-check, and signal handling for engine runs.

No container engine is needed: probes, ``Popen`` and the host are injected.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from texmini import cli, container, verify  # noqa: E402
from texmini._process import Terminated  # noqa: E402
from texmini.container import (  # noqa: E402
    APPLE_SPEC,
    DOCKER_SPEC,
    ContainerEngine,
    ContainerError,
    HostInfo,
    Mount,
    build_container_argv,
    check_plan,
    detect_container_engine,
    parse_image_ref,
    plan_container_run,
    prepare_image,
)
from texmini.model import FailureKind, TexMiniError  # noqa: E402
from test_verify import IMAGE as VERIFY_IMAGE, VerifyCase  # noqa: E402

DIGEST = "sha256:" + "a" * 64
IMAGE = f"ghcr.io/alexmill/texmini@{DIGEST}"
APPLE = ContainerEngine("container", "/opt/homebrew/bin/container", rootless=False)
DOCKER_CLASSIC = ContainerEngine("docker", "/usr/bin/docker", rootless=False, image_store="classic")
DOCKER_CONTAINERD = ContainerEngine("docker", "/usr/bin/docker", rootless=False, image_store="containerd")
MAC = HostInfo("darwin", "arm64", (27, 2, 1))
LINUX = HostInfo("linux", "x86_64")
WINDOWS = HostInfo("windows", "x86_64")
ENV_TAIL = [
    "-e", "TEXMINI_IN_CONTAINER=1",
    "-e", "HOME=/tmp",
    "-e", "SOURCE_DATE_EPOCH=1767225600",
    "-e", "FORCE_SOURCE_DATE=1",
    "-e", "TZ=UTC",
    "-e", f"TEXMINI_CONTAINER_IMAGE={IMAGE}",
    "-e", "TEXMINI_CONTAINER_PLATFORM=linux/amd64",
]


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


@contextlib.contextmanager
def _signal_handler(signum, handler):
    """Run with a known disposition for ``signum``, whatever the test runner set."""
    previous = signal.signal(signum, handler)
    try:
        yield
    finally:
        signal.signal(signum, previous)


def _ignore(_signum, _frame):
    pass


def _apple_listing(name=IMAGE, digest=DIGEST, platforms=(("linux", "amd64", None),),
                   manifest="sha256:" + "c" * 64):
    """The shape of `container image list --format json` (Apple container 1.8.0)."""
    variants = []
    for os_name, arch, variant in platforms:
        platform = {"architecture": arch, "os": os_name}
        if variant:
            platform["variant"] = variant
        variants.append({
            "config": {"architecture": arch, "os": os_name, "config": {}},
            "digest": manifest,
            "platform": platform,
            "size": 188062886,
        })
    return json.dumps([{
        "configuration": {
            "creationDate": "2026-12-22T19:29:23Z",
            "descriptor": {
                "digest": digest,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "size": 647,
            },
            "name": name,
        },
        "id": digest.split(":", 1)[1],
        "variants": variants,
    }])


class _Project(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "repo"
        self.paper = self.root / "papers" / "main"
        self.paper.mkdir(parents=True)
        (self.paper / "paper.tex").write_text("\\documentclass{article}\n", encoding="utf-8")

    def plan(self, argv, *, root=None, environ=None, bundle=None, offline=False, reproducible=True):
        root = root or self.root
        return plan_container_run(
            argv,
            tex_file="paper.tex",
            image=parse_image_ref(IMAGE),
            platform="linux/amd64",
            reproducible=reproducible,
            offline=offline,
            bundle=bundle,
            cwd=root / "papers" / "main" if root == self.root else root,
            environ=environ or {},
            source_date_epoch=lambda _source: "1767225600",
            run_git=lambda _directory: os.fspath(root),
        )


class AppleArgvTests(_Project):
    def test_exact_argv_for_a_plain_locked_build(self) -> None:
        plan = self.plan(["--container", "--locked", "--reproducible", "paper.tex"])
        for selinux in (False, True):
            argv = build_container_argv(APPLE, plan, host_ids=(501, 20), selinux=selinux)
            self.assertEqual(
                argv,
                [
                    "/opt/homebrew/bin/container", "run", "--rm", "--init",
                    "--progress", "none",
                    "--platform", "linux/amd64",
                    "--user", "501:20",
                    "--mount", f"type=bind,source={self.root},target=/work",
                    "-w", "/work/papers/main",
                    *ENV_TAIL,
                    IMAGE,
                    "--locked", "--reproducible", "paper.tex",
                ],
            )

    def _staged_argv(self, tar: Path):
        """Apple argv for ``--bundle TAR`` with its staging area (cleaned up by the test)."""
        plan = self.plan(
            ["--locked", "--container", "--bundle", os.fspath(tar), "paper.tex"],
            bundle=os.fspath(tar), offline=True,
        )
        staging = container.StagingArea(self.stage_parent)
        self.addCleanup(staging.cleanup)
        argv = container.prepare_container_command(
            APPLE, plan, host_ids=(501, 20), selinux=False, staging=staging,
            run=lambda _argv: _completed(stdout=_apple_listing()),
        )
        return plan, staging, argv

    def setUp(self) -> None:
        super().setUp()
        self.stage_parent = self.base / "tmp"
        self.stage_parent.mkdir()

    def test_bundle_tar_is_staged_into_a_private_read_only_directory(self) -> None:
        # One rule wherever the tarball lives: beside the document at the mount
        # root (where Apple 1.8.0's `-v FILE` emptied /work), in a project
        # subdirectory, outside the project, and in a path with spaces and ','.
        odd = self.base / "with space,comma"
        odd.mkdir()
        for tar in (
            self.root / "paper-bundle.tar",
            self.paper / "sub" / "paper-bundle.tar",
            self.base / "paper-bundle.tar",
            odd / "my bundle,v2.tar",
        ):
            with self.subTest(tar=tar):
                tar.parent.mkdir(parents=True, exist_ok=True)
                tar.write_bytes(b"bundle bytes")
                _plan, staging, argv = self._staged_argv(tar)
                [stage] = staging.directories
                self.assertEqual(stage.parent, self.stage_parent)
                self.assertEqual(
                    argv,
                    [
                        "/opt/homebrew/bin/container", "run", "--rm", "--init",
                        "--progress", "none",
                        "--platform", "linux/amd64",
                        "--network", "none",
                        "--user", "501:20",
                        "--mount", f"type=bind,source={self.root},target=/work",
                        "--mount", f"type=bind,source={stage},target=/texmini-bundle,readonly",
                        "-w", "/work/papers/main",
                        *ENV_TAIL,
                        IMAGE,
                        "--locked", "--bundle", f"/texmini-bundle/{tar.name}", "paper.tex",
                    ],
                )
                self.assertNotIn("-v", argv)
                self.assertNotIn("--pull=never", argv)
                staged = stage / tar.name
                self.assertEqual(staged.read_bytes(), b"bundle bytes")
                self.assertEqual(staged.stat().st_ino, tar.stat().st_ino, "hard link expected")
                staging.cleanup()
                self.assertFalse(stage.exists())
                self.assertEqual(tar.read_bytes(), b"bundle bytes", "the user's bundle is kept")

    def test_staging_copies_when_it_cannot_link(self) -> None:
        tar = self.base / "paper-bundle.tar"
        tar.write_bytes(b"bundle bytes")
        with patch.object(container.os, "link", side_effect=OSError(18, "Cross-device link")):
            _plan, staging, _argv = self._staged_argv(tar)
        staged = staging.directories[0] / tar.name
        self.assertEqual(staged.read_bytes(), b"bundle bytes")
        self.assertNotEqual(staged.stat().st_ino, tar.stat().st_ino)

    def test_staging_area_is_removed_when_the_run_is_interrupted(self) -> None:
        for raised in (Terminated(signal.SIGTERM), KeyboardInterrupt(), ContainerError("x")):
            with self.subTest(raised=type(raised).__name__), self.assertRaises(type(raised)):
                with container.StagingArea(self.stage_parent) as staging:
                    stage = staging.new_directory()
                    (stage / "b.tar").write_bytes(b"x")
                    raise raised
            self.assertFalse(stage.exists())
        self.assertEqual(list(self.stage_parent.iterdir()), [])

    def test_unstaged_file_mounts_are_refused_and_other_engines_unchanged(self) -> None:
        tar = self.root / "paper-bundle.tar"
        tar.write_bytes(b"")
        plan = self.plan(["--locked", "--bundle", os.fspath(tar), "paper.tex"],
                         bundle=os.fspath(tar), offline=True)
        with self.assertRaises(ContainerError) as raised:
            check_plan(APPLE_SPEC, plan)
        self.assertIn("staged", str(raised.exception))
        with self.assertRaises(ValueError):
            container.stage_file_mounts(APPLE_SPEC, plan, None)
        # Docker and podman keep the read-only file mount (argv as in 0.7.1).
        self.assertIs(container.stage_file_mounts(DOCKER_SPEC, plan, None), plan)
        argv = build_container_argv(
            ContainerEngine("docker", "/usr/bin/docker", rootless=False), plan,
            host_ids=(501, 20), selinux=False,
        )
        self.assertIn(f"type=bind,source={tar},target=/texmini-bundle.tar,readonly", argv)
        self.assertEqual(argv[argv.index("--bundle") + 1], "/texmini-bundle.tar")

    def test_bundle_directory_and_host_state_directory_use_mount(self) -> None:
        bundle = self.base / "bundle-dir"
        bundle.mkdir()
        state = self.base / "state"
        plan = self.plan(
            ["--locked", "--container", "--bundle", os.fspath(bundle), "paper.tex"],
            bundle=os.fspath(bundle), offline=True,
            environ={"TEXMINI_CONTAINER_STATE": os.fspath(state)},
        )
        check_plan(APPLE_SPEC, plan)
        argv = build_container_argv(APPLE, plan, host_ids=(501, 20), selinux=False)
        mounts = [argv[i + 1] for i, arg in enumerate(argv) if arg in {"--mount", "-v"}]
        self.assertEqual(
            mounts,
            [
                f"type=bind,source={self.root},target=/work",
                f"type=bind,source={state.resolve()},target=/var/lib/texmini",
                f"type=bind,source={bundle},target=/texmini-bundle,readonly",
            ],
        )

    def test_comma_in_the_project_path_falls_back_to_v(self) -> None:
        root = self.base / "a,b"
        root.mkdir()
        (root / "paper.tex").write_text("x", encoding="utf-8")
        plan = self.plan(["paper.tex"], root=root)
        argv = build_container_argv(APPLE, plan, host_ids=(501, 20), selinux=False)
        self.assertEqual(argv[argv.index("-v") + 1], f"{root}:/work")

    def test_colon_in_a_bundle_file_name_is_staged(self) -> None:
        if os.name == "nt":
            self.skipTest("':' cannot appear in a Windows file name")
        tar = self.base / "a:b.tar"
        tar.write_bytes(b"")
        _plan, staging, argv = self._staged_argv(tar)
        self.assertIn(f"type=bind,source={staging.directories[0]},target=/texmini-bundle,readonly",
                      argv)
        self.assertEqual(argv[argv.index("--bundle") + 1], "/texmini-bundle/a:b.tar")

    def test_named_volume_state_is_refused(self) -> None:
        plan = self.plan(["paper.tex"], environ={"TEXMINI_CONTAINER_STATE": "texmini-state"})
        with self.assertRaises(ContainerError) as raised:
            check_plan(APPLE_SPEC, plan)
        self.assertIn("absolute host directory", str(raised.exception))
        check_plan(DOCKER_SPEC, plan)

    def test_spec_without_a_platform_flag(self) -> None:
        plan = self.plan(["paper.tex"])
        synthetic = dataclasses.replace(DOCKER_SPEC, name="synthetic", platform_flag=None)
        argv = build_container_argv(
            ContainerEngine("docker", "/bin/engine", rootless=False), plan,
            host_ids=(501, 20), selinux=False, spec=synthetic,
        )
        self.assertNotIn("--platform", argv)
        self.assertEqual(argv[:6], ["/bin/engine", "run", "--rm", "--init", "--user", "501:20"])
        # The platform still reaches the in-image self-check.
        self.assertIn("TEXMINI_CONTAINER_PLATFORM=linux/amd64", argv)


class ImagePreparationTests(_Project):
    def _prepare(self, engine, plan, responses):
        calls = []

        def run(argv):
            calls.append(argv)
            return responses.pop(0)

        prepare_image(engine, plan, run)
        return calls

    def test_apple_pull_step_when_pulling_is_allowed(self) -> None:
        plan = self.plan(["paper.tex"])
        listing = ["/opt/homebrew/bin/container", "image", "list", "--format", "json"]
        pull = ["/opt/homebrew/bin/container", "image", "pull", "--progress", "none",
                "--platform", "linux/amd64", IMAGE]
        # Missing (or present only for another platform): pull exactly that platform.
        calls = self._prepare(APPLE, plan, [_completed(stdout="[]"), _completed()])
        self.assertEqual(calls, [listing, pull])
        calls = self._prepare(APPLE, plan, [
            _completed(stdout=_apple_listing(platforms=(("linux", "arm64", None),))), _completed(),
        ])
        self.assertEqual(calls, [listing, pull])
        # The pinned digest is already local for this platform: no pull.
        self.assertEqual(self._prepare(APPLE, plan, [_completed(stdout=_apple_listing())]), [listing])
        with self.assertRaises(ContainerError) as raised:
            self._prepare(APPLE, plan, [_completed(stdout="[]"),
                                        _completed(1, stderr="Error: 404 Not Found\n")])
        self.assertIn("could not pull", str(raised.exception))
        self.assertIn("404", str(raised.exception))
        # A mutable tag is always pulled.
        tagged = container.ContainerPlan(**{**plan.__dict__, "image": "ghcr.io/alexmill/texmini:dev"})
        self.assertEqual(
            self._prepare(APPLE, tagged, [_completed()]),
            [[*pull[:-1], "ghcr.io/alexmill/texmini:dev"]],
        )

    def test_apple_presence_check_when_pulling_is_not_allowed(self) -> None:
        tar = self.base / "bundle.tar"
        tar.write_bytes(b"")
        plan = self.plan(["--locked", "paper.tex"], bundle=os.fspath(tar), offline=True)
        self.assertFalse(plan.pull)
        calls = self._prepare(APPLE, plan, [_completed(stdout=_apple_listing())])
        self.assertEqual(calls, [["/opt/homebrew/bin/container", "image", "list", "--format", "json"]])
        refusals = {
            "only arm64 local": _apple_listing(platforms=(("linux", "arm64", None),)),
            "another digest": _apple_listing(digest="sha256:" + "b" * 64),
            "another name": _apple_listing(name=f"127.0.0.1:5000/texmini@{DIGEST}"),
            "nothing": "[]",
        }
        for label, listing in refusals.items():
            with self.subTest(label), self.assertRaises(ContainerError) as raised:
                self._prepare(APPLE, plan, [_completed(stdout=listing)])
            self.assertIn("image pull --platform linux/amd64", str(raised.exception))
        with self.assertRaises(ContainerError) as raised:
            self._prepare(APPLE, plan, [_completed(stdout='{"unexpected": true}')])
        self.assertIn("could not read", str(raised.exception))

    def test_apple_presence_treats_arm64_v8_as_arm64(self) -> None:
        image = parse_image_ref(IMAGE)
        listing = _apple_listing(platforms=(("linux", "arm64", "v8"),))
        self.assertTrue(container.apple_image_present(listing, image, "linux/arm64"))
        self.assertFalse(container.apple_image_present(listing, image, "linux/amd64"))
        both = _apple_listing(platforms=(("linux", "amd64", None), ("linux", "arm64", None)))
        self.assertTrue(container.apple_image_present(both, image, "linux/arm64/v8"))

    def test_apple_presence_for_a_reference_pinned_to_one_platform_manifest(self) -> None:
        # Real Apple 1.8.0 output for REGISTRY/IMAGE@<manifest digest>: the
        # store wraps the manifest in an index with a digest of its own.
        manifest = "sha256:" + "d" * 64
        image = parse_image_ref(f"127.0.0.1:5072/texmini@{manifest}")
        listing = _apple_listing(name=image.canonical, digest="sha256:" + "e" * 64, manifest=manifest)
        self.assertTrue(container.apple_image_present(listing, image, "linux/amd64"))
        self.assertFalse(container.apple_image_present(listing, image, "linux/arm64"))
        other = _apple_listing(name=image.canonical, digest="sha256:" + "e" * 64)
        self.assertFalse(container.apple_image_present(other, image, "linux/amd64"))

    def test_docker_classic_store_refuses_another_platform(self) -> None:
        plan = self.plan(["paper.tex"])
        with self.assertRaises(ContainerError) as raised:
            self._prepare(DOCKER_CLASSIC, plan, [_completed(stdout="linux/arm64/v8\n")])
        message = str(raised.exception)
        self.assertIn("holds", message)
        self.assertIn("linux/arm64", message)
        self.assertIn("never substitutes", message)
        self.assertIn(f"docker pull --platform linux/amd64 {IMAGE}", message)
        calls = self._prepare(DOCKER_CLASSIC, plan, [_completed(stdout="linux/amd64\n")])
        self.assertEqual(calls[0][:4], ["/usr/bin/docker", "image", "inspect", "--format"])
        self.assertEqual(calls[0][-1], IMAGE)
        self.assertEqual(len(self._prepare(DOCKER_CLASSIC, plan, [_completed(1, stderr="No such image")])), 1)
        # The containerd store and podman keep every platform, and an unknown
        # store (for example a docker CLI on podman's socket) is not guessed at:
        # nothing to check.
        self.assertEqual(self._prepare(DOCKER_CONTAINERD, plan, []), [])
        unknown = ContainerEngine("docker", "/usr/bin/docker", rootless=False, image_store=None)
        self.assertEqual(self._prepare(unknown, plan, []), [])
        podman = ContainerEngine("podman", "/usr/bin/podman", rootless=True)
        self.assertEqual(self._prepare(podman, plan, []), [])


class DetectionTests(unittest.TestCase):
    def _run(self, responses):
        calls = []

        def run(args):
            calls.append(args)
            key = " ".join(args[1:])
            value = responses[key]
            if isinstance(value, BaseException):
                raise value
            return value

        return run, calls

    APPLE_OK = {
        "--version": _completed(stdout="container CLI version 1.8.0 (build: release, commit: unspeci)\n"),
        "system status --format json": _completed(stdout='{"status":"running"}'),
    }

    def test_apple_is_used_on_a_recent_apple_silicon_mac(self) -> None:
        run, calls = self._run(self.APPLE_OK)
        engine = detect_container_engine(
            environ={}, which=lambda n: "/opt/homebrew/bin/container" if n == "container" else None,
            run=run, host=MAC,
        )
        self.assertEqual((engine.name, engine.executable), ("container", "/opt/homebrew/bin/container"))
        self.assertEqual(calls[-1][1:], ["system", "status", "--format", "json"])

    def test_apple_is_never_picked_off_macos(self) -> None:
        run, _ = self._run(self.APPLE_OK)
        only_container = lambda n: f"/usr/bin/{n}" if n == "container" else None  # noqa: E731
        for host in (LINUX, WINDOWS):
            with self.subTest(host=host.system), self.assertRaises(ContainerError) as raised:
                detect_container_engine(environ={}, which=only_container, run=run, host=host)
            self.assertIn("neither was found", str(raised.exception))

    def test_forcing_container_on_windows_names_the_wsl_cli(self) -> None:
        run, calls = self._run(self.APPLE_OK)
        for value in ("container", "C:\\Tools\\container.exe"):
            with self.subTest(value=value), self.assertRaises(ContainerError) as raised:
                detect_container_engine(
                    environ={"TEXMINI_CONTAINER_ENGINE": value}, which=lambda n: n, run=run, host=WINDOWS
                )
            self.assertIn("Microsoft's WSL container CLI", str(raised.exception))
        self.assertEqual(calls, [])

    def test_host_gate_for_intel_and_old_macs(self) -> None:
        run, _ = self._run(self.APPLE_OK)
        for host, text in (
            (HostInfo("darwin", "x86_64", (27, 0)), "Apple silicon"),
            (HostInfo("darwin", "arm64", (15, 6)), "macOS 26 or later"),
            (HostInfo("darwin", "arm64", None), "macOS 26 or later"),
            (LINUX, "only on macOS"),
        ):
            with self.subTest(host=host), self.assertRaises(ContainerError) as raised:
                detect_container_engine(
                    environ={"TEXMINI_CONTAINER_ENGINE": "container"}, which=lambda n: n,
                    run=run, host=host,
                )
            self.assertIn(text, str(raised.exception))

    def test_identity_and_minimum_version(self) -> None:
        which = lambda n: "/usr/local/bin/container"  # noqa: E731
        for version, text in (
            (_completed(stdout="container version 0.3.1\n"), "not Apple's container CLI"),
            (_completed(stdout="Docker version 29\n"), "not Apple's container CLI"),
            (_completed(1, stderr="boom"), "not Apple's container CLI"),
            (_completed(stdout="container CLI version 1.7.9 (build: release)\n"), "too old"),
        ):
            run, calls = self._run({**self.APPLE_OK, "--version": version})
            with self.subTest(version=version.stdout), self.assertRaises(ContainerError) as raised:
                detect_container_engine(
                    environ={"TEXMINI_CONTAINER_ENGINE": "container"}, which=which, run=run, host=MAC
                )
            self.assertIn(text, str(raised.exception))
            self.assertEqual(len(calls), 1, "no probe after a failed identity check")
        run, _ = self._run({**self.APPLE_OK, "--version": _completed(stdout="container CLI version 1.10.0\n")})
        self.assertEqual(
            detect_container_engine(environ={"TEXMINI_CONTAINER_ENGINE": "container"},
                                    which=which, run=run, host=MAC).name,
            "container",
        )

    def test_apple_services_not_running(self) -> None:
        run, _ = self._run({**self.APPLE_OK, "system status --format json":
                            _completed(1, stdout='{"status":"unregistered"}')})
        with self.assertRaises(ContainerError) as raised:
            detect_container_engine(environ={}, which=lambda n: "/x/container" if n == "container" else None,
                                    run=run, host=MAC)
        message = str(raised.exception)
        self.assertEqual(raised.exception.kind, FailureKind.CONTAINER_UNAVAILABLE)
        self.assertIn("container system start", message)
        self.assertIn("unregistered", message)

    def test_order_docker_podman_then_container(self) -> None:
        responses = {
            **self.APPLE_OK,
            "--version": _completed(stdout="Docker version 29.8.2\n"),
            "info --format {{json .}}": _completed(stdout=json.dumps({"OSType": "linux"})),
            "info --format {{.Host.Security.Rootless}}": _completed(stdout="false\n"),
        }
        run, _ = self._run(responses)
        for available, expected in (
            ({"docker", "podman", "container"}, "docker"),
            ({"podman", "container"}, "podman"),
        ):
            with self.subTest(expected=expected):
                engine = detect_container_engine(
                    environ={}, which=lambda n, a=available: f"/bin/{n}" if n in a else None,
                    run=run, host=MAC,
                )
                self.assertEqual(engine.name, expected)

    def _docker(self, info, returncode=0):
        run, _ = self._run({
            "--version": _completed(stdout="Docker version 29.8.2\n"),
            "info --format {{json .}}": _completed(returncode, stdout=json.dumps(info)),
        })
        return detect_container_engine(environ={}, which=lambda n: "/bin/docker", run=run, host=LINUX)

    def test_docker_json_probe(self) -> None:
        classic = self._docker({
            "OSType": "linux", "ServerErrors": None, "Driver": "overlay2",
            "DriverStatus": [["Backing Filesystem", "btrfs"], ["Supports d_type", "true"]],
            "SecurityOptions": ["name=seccomp,profile=builtin", "name=cgroupns"],
        })
        self.assertEqual((classic.rootless, classic.image_store), (False, "classic"))
        containerd = self._docker({
            "OSType": "linux", "Driver": "overlayfs",
            "DriverStatus": [["driver-type", "io.containerd.snapshotter.v1"]],
            "SecurityOptions": ["name=seccomp,profile=default", "name=rootless"],
        })
        self.assertEqual((containerd.rootless, containerd.image_store), (True, "containerd"))
        self.assertIsNone(self._docker({"OSType": "linux", "Driver": "overlay"}).image_store)
        with self.assertRaises(ContainerError) as raised:
            self._docker({"OSType": "windows", "Driver": "windowsfilter"})
        self.assertIn("Docker is running Windows containers; switch Docker Desktop to Linux containers", str(raised.exception))
        with self.assertRaises(ContainerError) as raised:
            self._docker({"OSType": "", "ServerErrors": ["Cannot connect to the Docker daemon"]})
        self.assertIn("not responding (Cannot connect to the Docker daemon)", str(raised.exception))
        run, _ = self._run({"--version": _completed(stdout="Docker version 29\n"),
                            "info --format {{json .}}": _completed(stdout="not json")})
        with self.assertRaises(ContainerError):
            detect_container_engine(environ={}, which=lambda n: "/bin/docker", run=run, host=LINUX)


class WindowsPathTests(unittest.TestCase):
    def test_relative_windows_paths_become_posix(self) -> None:
        convert = container.relative_to_posix
        self.assertEqual(convert("chapters\\paper.tex", PureWindowsPath), "chapters/paper.tex")
        self.assertEqual(convert("..\\shared\\refs.bib", PureWindowsPath), "../shared/refs.bib")
        self.assertEqual(convert("build", PureWindowsPath), "build")
        for unchanged in ("C:\\work\\paper.tex", "\\\\server\\share\\x.tex", "\\rooted.tex"):
            self.assertEqual(convert(unchanged, PureWindowsPath), unchanged)
        self.assertEqual(convert("odd\\name.tex", PurePosixPath), "odd\\name.tex")

    def test_forwarded_arguments_convert_only_paths(self) -> None:
        cwd = Path.cwd()
        argv = [
            "--container", "--locked", "--reproducible",
            "--receipt=out\\paper.receipt.json",
            "-outdir=build\\pdf", "-auxdir=build\\aux", "--output-directory=o\\d",
            "-jobname=final", "-e", "$pdflatex='pdflatex %O \\input{%S}'",
            "-r", "config\\latexmkrc", "-synctex=1",
            "chapters\\paper.tex", "refs\\main.bib",
        ]
        forwarded = container.forward_texmini_args(argv, cwd, cwd, None, PureWindowsPath)
        self.assertEqual(
            forwarded,
            [
                "--locked", "--reproducible",
                "--receipt=out/paper.receipt.json",
                "-outdir=build/pdf", "-auxdir=build/aux", "--output-directory=o/d",
                "-jobname=final", "-e", "$pdflatex='pdflatex %O \\input{%S}'",
                "-r", "config/latexmkrc", "-synctex=1",
                "chapters/paper.tex", "refs/main.bib",
            ],
        )
        self.assertEqual(container.forward_texmini_args(argv, cwd, cwd, None, PurePosixPath), argv[1:])

    def test_unc_mount_roots_are_refused(self) -> None:
        check = container.unc_mount_root_error
        for root in (
            "\\\\server\\share\\papers",
            "\\\\wsl$\\Ubuntu\\home\\me\\paper",
            "\\\\wsl.localhost\\Ubuntu\\home\\me",
            "//server/share/papers",
            "\\\\?\\UNC\\server\\share\\papers",
        ):
            with self.subTest(root=root):
                message = check(root, PureWindowsPath)
                self.assertIsNotNone(message)
                self.assertIn("WSL2", message)
                self.assertIn("local drive", message)
        for root in ("C:\\Users\\me\\paper", "\\\\?\\C:\\Users\\me", "D:\\p"):
            self.assertIsNone(check(root, PureWindowsPath), root)
        self.assertIsNone(check("/home/me/paper", PurePosixPath))


class PlatformSelfCheckTests(unittest.TestCase):
    def test_table(self) -> None:
        cases = [
            ("linux/amd64", "x86_64", None),
            ("linux/arm64", "aarch64", None),
            ("linux/arm64", "arm64", None),
            ("linux/arm64/v8", "aarch64", None),
            ("linux/amd64", "aarch64", "The container runs linux/arm64, but linux/amd64 was required."),
            ("linux/arm64", "x86_64", "The container runs linux/amd64, but linux/arm64 was required."),
            ("linux/arm/v7", "armv7l", "an unknown machine type (armv7l)"),
            ("linux/amd64", "", "an unknown machine type (empty)"),
        ]
        for expected, machine, text in cases:
            with self.subTest(expected=expected, machine=machine):
                message = container.container_platform_mismatch(expected, machine)
                if text is None:
                    self.assertIsNone(message)
                else:
                    self.assertIn(text, message)
                    self.assertIn("The engine did not honour the platform; nothing was built.", message)

    def test_check_only_inside_the_image_with_a_platform(self) -> None:
        env = {"TEXMINI_CONTAINER_PLATFORM": "linux/amd64"}
        container.check_container_platform(env, machine="aarch64", in_image=False)
        container.check_container_platform({}, machine="aarch64", in_image=True)
        container.check_container_platform(env, machine="x86_64", in_image=True)
        with self.assertRaises(ContainerError) as raised:
            container.check_container_platform(env, machine="aarch64", in_image=True)
        self.assertEqual(raised.exception.kind, FailureKind.CONTAINER_PLATFORM)

    def test_cli_exits_78_before_building(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "paper.tex").write_text("x", encoding="utf-8")
            previous = Path.cwd()
            stdout, stderr = io.StringIO(), io.StringIO()
            os.chdir(directory)
            try:
                with patch.dict(os.environ, {"TEXMINI_CONTAINER_PLATFORM": "linux/s390x",
                                             "TEXMINI_IN_CONTAINER": "1"}), \
                        patch.object(container, "in_texmini_image", return_value=True), \
                        patch.object(cli, "run_tinytex_backend") as build, \
                        redirect_stdout(stdout), redirect_stderr(stderr):
                    code = cli.main(["paper.tex"])
            finally:
                os.chdir(previous)
        self.assertEqual(code, container.EXIT_CONTAINER_PLATFORM)
        self.assertEqual(code, 78)
        self.assertIn("but linux/s390x was required", stderr.getvalue())
        build.assert_not_called()

    def test_host_build_reports_the_failure_kind(self) -> None:
        errors = []
        reporter = SimpleNamespace(error=errors.append, warning=errors.append)
        process = SimpleNamespace(wait=lambda timeout=None: 78)
        code = container.run_engine(["docker", "run"], reporter=reporter,
                                    popen=lambda argv: process, forward_signals=False)
        self.assertEqual(code, 78)  # not an engine failure code: passed through


class PlatformSupportTests(unittest.TestCase):
    MESSAGE = "texMini container builds support linux/amd64 and linux/arm64"

    def _resolve(self, cli_platform=None, lock_platform=None, *, locked=False):
        lock = SimpleNamespace(container_image=IMAGE, container_platform=lock_platform)
        return container.resolve_container_image(
            IMAGE if not locked else None, cli_platform, lock, locked=locked, lock_mode=False,
        )

    def test_only_amd64_and_arm64_are_accepted_on_the_host(self) -> None:
        for platform in ("linux/amd64", "linux/arm64", "linux/arm64/v8"):
            with self.subTest(platform=platform):
                self.assertEqual(self._resolve(platform)[1], platform)
                self.assertEqual(self._resolve(lock_platform=platform, locked=True)[1], platform)
        for platform in ("linux/arm/v7", "linux/amd64/v2", "linux/ppc64le", "linux/s390x",
                         "linux/386", "linux/riscv64"):
            with self.subTest(platform=platform):
                for kwargs in ({"cli_platform": platform},
                               {"lock_platform": platform, "locked": True}):
                    with self.assertRaises(TexMiniError) as raised:
                        self._resolve(**kwargs)
                    self.assertIn(self.MESSAGE, str(raised.exception))
                    self.assertIn(platform, str(raised.exception))

    def test_a_lock_naming_another_platform_still_loads(self) -> None:
        # Only container builds refuse it; native builds keep working.
        self.assertEqual(container.parse_platform("linux/arm/v7"), "linux/arm/v7")


class ReservedExitStatusTests(unittest.TestCase):
    def _main(self, returncode, environ=None):
        from texmini.model import BuildOutcome

        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "paper.tex").write_text("x", encoding="utf-8")
            previous = Path.cwd()
            stderr = io.StringIO()
            os.chdir(directory)
            try:
                with patch.dict(os.environ, environ or {}), \
                        patch.object(container, "in_texmini_image", return_value=True), \
                        patch("texmini.project.resolve_engine", return_value="pdflatex"), \
                        patch.object(cli, "run_tinytex_backend",
                                     return_value=BuildOutcome(returncode, 0.1, False)), \
                        redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    return cli.main(["paper.tex"]), stderr.getvalue()
            finally:
                os.chdir(previous)

    def test_latexmk_status_78_is_an_ordinary_build_failure(self) -> None:
        # A project latexmkrc doing `exit 78` must not look like the platform check,
        # natively or inside the image on the right platform.
        in_image = {"TEXMINI_CONTAINER_PLATFORM": "linux/amd64", "TEXMINI_IN_CONTAINER": "1"}
        with patch("platform.machine", return_value="x86_64"):
            for environ in ({}, in_image):
                with self.subTest(in_image=bool(environ)):
                    self.assertEqual(self._main(78, environ)[0], 1)
        self.assertEqual(self._main(12)[0], 12, "other latexmk statuses pass through")

    def test_host_message_states_only_the_status(self) -> None:
        message = container.platform_refusal_message("linux/amd64")
        self.assertIn("the container exited with status 78", message)
        self.assertIn("linux/amd64", message)
        self.assertNotIn("container_platform", message)


class VerifyPlatformRefusalTests(VerifyCase):
    container_image = VERIFY_IMAGE

    def test_platform_refusal_status_is_a_failed_rebuild_not_inconclusive(self) -> None:
        # An older image or a latexmkrc can also exit 78: nothing is softened on it.
        with patch.object(container, "selinux_enforcing", return_value=False):
            result = self.verify(
                run_engine=lambda argv: container.EXIT_CONTAINER_PLATFORM,
                detect_engine=lambda: ContainerEngine("docker", "/usr/bin/docker", rootless=False),
            )
        self.assertEqual((result.status, result.exit_code), ("rebuild_failed", 1))
        self.assertIn("failed with exit 78", result.message)
        self.assertIn("platform check", result.message)
        payload = result.to_dict()
        rebuild = next(c for c in payload["checks"] if c["name"] == "rebuild")
        self.assertEqual(rebuild["detail"], "exit 78 (platform refusal status)")

    def test_apple_rebuild_from_a_bundle_tarball_stages_it_and_cleans_up(self) -> None:
        tar = Path(self._tmp.name) / "paper-bundle.tar"
        tar.write_bytes(b"bundle")
        digest = VERIFY_IMAGE.split("@", 1)[1]
        seen = {}

        def engine(argv):
            mount = next(a for a in argv if a.endswith("target=/texmini-bundle,readonly"))
            stage = Path(mount.split("source=", 1)[1].split(",", 1)[0])
            seen["stage"] = stage
            seen["staged"] = (stage / tar.name).read_bytes()
            seen["bundle"] = argv[argv.index("--bundle") + 1]
            raise Terminated(signal.SIGTERM)

        with patch.object(container, "selinux_enforcing", return_value=False), \
                patch.object(container, "_run_quiet",
                             return_value=_completed(stdout=_apple_listing(VERIFY_IMAGE, digest))), \
                self.assertRaises(Terminated):
            self.verify(run_engine=engine, detect_engine=lambda: APPLE, bundle=os.fspath(tar))
        self.assertEqual(seen["staged"], b"bundle")
        self.assertEqual(seen["bundle"], "/texmini-bundle/paper-bundle.tar")
        self.assertFalse(seen["stage"].exists(), "the staged bundle directory was not removed")
        self.assertEqual(tar.read_bytes(), b"bundle")


class _FakeProcess:
    """Scripted engine CLI: ``waits`` lists what each wait() returns or raises."""

    def __init__(self, waits):
        self.waits = list(waits)
        self.signals = []
        self.timeouts = []
        self.killed = False

    def wait(self, timeout=None):
        self.timeouts.append(timeout)
        outcome = self.waits.pop(0)
        if isinstance(outcome, BaseException) or (
            isinstance(outcome, type) and issubclass(outcome, BaseException)
        ):
            raise outcome
        return outcome

    def send_signal(self, signum):
        self.signals.append(signum)

    def kill(self):
        self.killed = True

    def terminate(self):
        self.signals.append("terminate")


@unittest.skipIf(os.name == "nt", "POSIX signal escalation (Windows keeps the 0.7.1 behaviour)")
class RunEngineSignalTests(unittest.TestCase):
    def _run(self, process, grace=(5.0, 10.0)):
        warnings = []
        reporter = SimpleNamespace(error=warnings.append, warning=warnings.append)
        with self.assertRaises(KeyboardInterrupt):
            container.run_engine(["engine", "run"], reporter=reporter, popen=lambda argv: process,
                                 grace=grace, forward_signals=False)
        return warnings

    def test_ctrl_c_escalates_sigint_sigterm_kill(self) -> None:
        timeout = subprocess.TimeoutExpired("engine", 1)
        process = _FakeProcess([KeyboardInterrupt, timeout, timeout, -9])
        warnings = self._run(process, grace=(5.0, 10.0))
        self.assertEqual(process.signals, [signal.SIGINT, signal.SIGTERM])
        self.assertTrue(process.killed)
        self.assertEqual(process.timeouts, [None, 5.0, 10.0, None])
        self.assertEqual(len(warnings), 1)
        self.assertIn("the engine did not stop; the container may still be running", warnings[0])

    def test_engine_that_stops_after_sigint_is_not_escalated(self) -> None:
        process = _FakeProcess([KeyboardInterrupt, 130])
        self.assertEqual(self._run(process, grace=(0.5, 1.0)), [])
        self.assertEqual(process.signals, [signal.SIGINT])
        self.assertEqual(process.timeouts, [None, 0.5])
        self.assertFalse(process.killed)

    def test_second_ctrl_c_skips_the_rest_of_the_grace_period(self) -> None:
        process = _FakeProcess([KeyboardInterrupt, KeyboardInterrupt, 143])
        self.assertEqual(self._run(process), [])
        self.assertEqual(process.signals, [signal.SIGINT, signal.SIGTERM])

    def test_forwarding_handler(self) -> None:
        process = _FakeProcess([])
        forwarder = container._SignalForwarder(process)
        forwarder.handle(signal.SIGTERM, None)
        forwarder.handle(signal.SIGHUP, None)
        self.assertEqual(process.signals, [signal.SIGTERM, signal.SIGHUP])
        self.assertEqual(forwarder.received, signal.SIGHUP)

    def test_sigterm_is_forwarded_then_reraised_and_handlers_restored(self) -> None:
        class Engine(_FakeProcess):
            def wait(self, timeout=None):
                signal.raise_signal(signal.SIGTERM)  # delivered to texMini itself
                return 143

        with _signal_handler(signal.SIGTERM, _ignore):
            before = signal.getsignal(signal.SIGTERM)
            process = Engine([])
            with self.assertRaises(Terminated) as raised:
                container.run_engine(["engine", "run"], popen=lambda argv: process)
            self.assertEqual(process.signals, [signal.SIGTERM])
            self.assertEqual(raised.exception.exit_code, 143)
            self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_sigterm_while_the_engine_starts_stops_it(self) -> None:
        # The signal arrives after Popen created the engine CLI but before
        # run_engine could have installed its forwarder (review/race.py).
        from texmini._process import termination_signals

        started = []

        def popen(argv):
            process = subprocess.Popen(["sleep", "30"])
            started.append(process)
            os.kill(os.getpid(), signal.SIGTERM)
            return process

        with _signal_handler(signal.SIGTERM, signal.SIG_DFL), termination_signals():
            try:
                with self.assertRaises(Terminated) as raised:
                    container.run_engine(["docker", "run"], popen=popen)
            finally:
                for process in started:
                    if process.poll() is None:
                        process.kill()
                        process.wait()
                        self.fail("the engine CLI was orphaned")
        self.assertEqual(raised.exception.signum, signal.SIGTERM)
        self.assertEqual(started[0].returncode, -signal.SIGTERM, "SIGTERM was forwarded")

    def test_ctrl_c_while_the_engine_starts_interrupts_it(self) -> None:
        process = _FakeProcess([130])

        def popen(argv):
            signal.raise_signal(signal.SIGINT)
            return process

        with _signal_handler(signal.SIGINT, signal.default_int_handler):
            with self.assertRaises(KeyboardInterrupt):
                container.run_engine(["engine", "run"], popen=popen, forward_signals=False,
                                     reporter=SimpleNamespace(error=print, warning=print))
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
        self.assertEqual(process.signals, [signal.SIGINT], "the engine got the Ctrl-C")

    def test_deferred_signals_keep_ignored_signals_ignored(self) -> None:
        from texmini._process import deferred_signals

        received = []
        with _signal_handler(signal.SIGINT, signal.SIG_IGN), \
                _signal_handler(signal.SIGHUP, lambda signum, _f: received.append(signum)):
            with deferred_signals():
                signal.raise_signal(signal.SIGINT)
                signal.raise_signal(signal.SIGHUP)
                self.assertEqual(received, [], "held back inside the block")
            self.assertEqual(received, [signal.SIGHUP])
            self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)

    def test_cli_maps_interrupts_to_exit_codes(self) -> None:
        # Whatever SIGTERM's disposition in the runner, main() restores it.
        before = signal.getsignal(signal.SIGTERM)
        for raised, code, text in (
            (KeyboardInterrupt(), 130, "Interrupted."),
            (Terminated(signal.SIGTERM), 143, "Terminated (SIGTERM)."),
            (Terminated(signal.SIGHUP), 129, "Terminated (SIGHUP)."),
        ):
            stderr = io.StringIO()
            with self.subTest(code=code), patch.object(cli, "_traced_main", side_effect=raised), \
                    redirect_stderr(stderr):
                self.assertEqual(cli.main(["paper.tex"]), code)
            self.assertIn(text, stderr.getvalue())
        self.assertIs(signal.getsignal(signal.SIGTERM), before)


FAKE_LATEXMK = """#!/bin/sh
# Stands in for latexmk: a grandchild (like pdflatex) inherits stdout and outlives us.
echo $$ > "$LATEXMK_PID_FILE.tmp" && mv "$LATEXMK_PID_FILE.tmp" "$LATEXMK_PID_FILE"
sleep 300 &
echo $! > "$GRANDCHILD_PID_FILE"
echo started
wait
"""

DRIVER = """
import os, signal, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from texmini import build, reporting
from texmini._process import Terminated, termination_signals
mode, work, sigint = sys.argv[2], Path(sys.argv[3]), sys.argv[4]
# Set the dispositions explicitly: the test runner's must not matter.
signal.signal(signal.SIGINT, signal.SIG_IGN if sigint == "ignored" else signal.default_int_handler)
signal.signal(signal.SIGTERM, signal.SIG_DFL)
env = dict(os.environ)
with termination_signals():
    try:
        if mode == "layout":
            build.run_tinytex_compile_with_layout(
                "pdflatex", ["paper.tex"], "paper.tex", work, env=env, cwd=work)
        else:
            build.run_tinytex_compile(
                "pdflatex", ["paper.tex"], work, env=env, cwd=work,
                reporter=reporting.Reporter(mode == "verbose"))
    except KeyboardInterrupt:
        sys.exit(130)
    except Terminated as terminated:
        sys.exit(terminated.exit_code)
sys.exit(0)
"""


@unittest.skipIf(os.name == "nt", "process groups and signals to a PID are POSIX")
class RealInterruptTests(unittest.TestCase):
    """A grandchild holding latexmk's stdout must not block or outlive texMini."""

    def _interrupt(self, mode: str, signum: int, expected: int, sigint: str = "default") -> None:
        import time

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            bin_dir = work / "bin"
            bin_dir.mkdir()
            latexmk = bin_dir / "latexmk"
            latexmk.write_text(FAKE_LATEXMK, encoding="utf-8")
            latexmk.chmod(0o755)
            pid_file = work / "grandchild.pid"
            latexmk_pid_file = work / "latexmk.pid"
            env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                   "GRANDCHILD_PID_FILE": os.fspath(pid_file),
                   "LATEXMK_PID_FILE": os.fspath(latexmk_pid_file)}
            src = os.fspath(Path(__file__).resolve().parents[1] / "src")
            process = subprocess.Popen(
                [sys.executable, "-c", DRIVER, src, mode, os.fspath(work), sigint],
                env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 20
                while not (pid_file.is_file() and pid_file.read_text().strip()):
                    self.assertLess(time.monotonic(), deadline, "fake latexmk did not start")
                    time.sleep(0.05)
                grandchild = int(pid_file.read_text().strip())
                time.sleep(0.3)
                started = time.monotonic()
                os.kill(process.pid, signum)  # texMini's PID alone, not its group
                returncode = process.wait(timeout=5)
                self.assertLess(time.monotonic() - started, 5)
                self.assertEqual(returncode, expected)
                deadline = time.monotonic() + 3
                while _alive(grandchild) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(_alive(grandchild), "the grandchild outlived texMini")
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                _kill_fake_latexmk(latexmk_pid_file, pid_file)

    def test_sigint_layout_compile(self) -> None:
        self._interrupt("layout", signal.SIGINT, 130)

    def test_sigterm_layout_compile(self) -> None:
        self._interrupt("layout", signal.SIGTERM, 143)

    def test_sigint_forced_compile(self) -> None:
        self._interrupt("quiet", signal.SIGINT, 130)

    def test_sigterm_forced_verbose_compile(self) -> None:
        self._interrupt("verbose", signal.SIGTERM, 143)

    def test_sigterm_with_sigint_ignored(self) -> None:
        # A shell background job starts texMini with SIGINT ignored: SIGTERM
        # still stops latexmk's whole group, and Ctrl-C stays ignored.
        self._interrupt("layout", signal.SIGTERM, 143, sigint="ignored")
        self._interrupt("quiet", signal.SIGTERM, 143, sigint="ignored")


@unittest.skipIf(os.name == "nt", "process groups and signals to a PID are POSIX")
class LatexmkStartRaceTests(unittest.TestCase):
    """A signal right after latexmk is created must still stop it (no orphan)."""

    def _race(self, compile_):
        from texmini._process import termination_signals

        real_popen = subprocess.Popen
        started = []

        def popen(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            started.append(process)
            os.kill(os.getpid(), signal.SIGTERM)
            return process

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            bin_dir = work / "bin"
            bin_dir.mkdir()
            latexmk = bin_dir / "latexmk"
            latexmk.write_text(FAKE_LATEXMK, encoding="utf-8")
            latexmk.chmod(0o755)
            env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                   "GRANDCHILD_PID_FILE": os.fspath(work / "grandchild.pid"),
                   "LATEXMK_PID_FILE": os.fspath(work / "latexmk.pid")}
            try:
                with _signal_handler(signal.SIGTERM, signal.SIG_DFL), termination_signals(), \
                        patch.object(subprocess, "Popen", popen):
                    with self.assertRaises(Terminated):
                        compile_(work, env)
            finally:
                orphaned = [p for p in started if p.poll() is None]
                for process in orphaned:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
            self.assertEqual(len(started), 1)
            self.assertEqual(orphaned, [], "latexmk was orphaned")

    def test_layout_compile(self) -> None:
        from texmini import build

        self._race(lambda work, env: build.run_tinytex_compile_with_layout(
            "pdflatex", ["paper.tex"], "paper.tex", work, env=env, cwd=work))

    def test_forced_compile(self) -> None:
        from texmini import build, reporting

        self._race(lambda work, env: build.run_tinytex_compile(
            "pdflatex", ["paper.tex"], work, env=env, cwd=work, reporter=reporting.Reporter(False)))


def _kill_fake_latexmk(latexmk_pid_file: Path, grandchild_pid_file: Path) -> None:
    """Test clean-up: latexmk leads its own session, so texMini's group kill misses it."""
    for path, group in ((latexmk_pid_file, True), (grandchild_pid_file, False)):
        try:
            pid = int(path.read_text().strip())
        except (OSError, ValueError):
            continue
        if not _alive(pid):
            continue
        try:
            (os.killpg if group else os.kill)(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers kill(0); treat an exited (reaped or zombie) child as gone.
    try:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                               text=True, check=False).stdout.strip()
    except OSError:
        return True
    return bool(state) and not state.startswith("Z")


if __name__ == "__main__":
    unittest.main()
