"""Offline tests for opt-in container builds (--container, Milestone 3).

No container engine is needed: engine probes and subprocesses are patched.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from texmini import __version__, cli, container, lockfile, model  # noqa: E402
from texmini.container import (  # noqa: E402
    ContainerEngine,
    ContainerError,
    Mount,
    build_container_argv,
    detect_container_engine,
    parse_image_ref,
    plan_container_run,
    resolve_container_image,
)
from texmini.model import FailureKind, TexMiniError  # noqa: E402

DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
IMAGE = f"ghcr.io/alexmill/texmini@{DIGEST}"
REPOSITORY = "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet"
DOCKER = ContainerEngine("docker", "/usr/bin/docker", rootless=False)
PODMAN = ContainerEngine("podman", "/usr/bin/podman", rootless=True)


def _lock(image=None, platform=None):
    return model.ProjectLock(
        schema_version=1,
        texmini_version=__version__,
        snapshot_id="tl-2026.08",
        repository=REPOSITORY,
        tlpdb_sha256="f" * 64,
        tlpdb_path="tlpkg/texlive.tlpdb.xz",
        engine="pdflatex",
        shell_escape=False,
        packages=(model.LockedPackage("geometry", 78315),),
        container_image=image,
        container_platform=platform,
    )


def _no_git(_directory):
    return None


def _epoch(_source):
    return "1767225600"


class ImageReferenceTests(unittest.TestCase):
    def test_accepts_registry_port_path_tag_and_digest(self) -> None:
        ref = parse_image_ref(f"127.0.0.1:5000/team/texmini:0.8.0@{DIGEST}")
        self.assertEqual(ref.name, "127.0.0.1:5000/team/texmini")
        self.assertEqual(ref.tag, "0.8.0")
        self.assertTrue(ref.pinned)
        # Tag + digest is stored canonically without the (ignored) tag.
        self.assertEqual(ref.canonical, f"127.0.0.1:5000/team/texmini@{DIGEST}")
        self.assertEqual(parse_image_ref(f"localhost/texmini@{DIGEST}").name, "localhost/texmini")
        self.assertEqual(parse_image_ref("library/ubuntu").name, "library/ubuntu")

    def test_tags_are_unpinned(self) -> None:
        for value in ("ghcr.io/alexmill/texmini:latest", "ghcr.io/alexmill/texmini:v0.7", "texmini"):
            self.assertFalse(parse_image_ref(value).pinned, value)

    def test_rejects_malformed_references(self) -> None:
        for value in (
            "",
            " texmini",
            "ghcr.io/alexmill/texmini@sha256:abc",
            "ghcr.io/alexmill/texmini@sha256:" + "A" * 64,
            "ghcr.io/alexmill/texmini@sha512:" + "a" * 64,
            "ghcr.io/Alexmill/texmini",
            "ghcr.io/alexmill/texmini:bad tag",
            "ghcr.io//texmini",
        ):
            with self.subTest(value=value), self.assertRaises(TexMiniError):
                parse_image_ref(value)


class ImageResolutionTests(unittest.TestCase):
    def test_locked_requires_an_image_in_the_lock(self) -> None:
        for cli_image in (None, IMAGE):
            with self.subTest(cli_image=cli_image), self.assertRaises(ContainerError) as raised:
                resolve_container_image(cli_image, None, _lock(), locked=True, lock_mode=False)
            self.assertEqual(raised.exception.kind, FailureKind.LOCK_DRIFT)
            self.assertIn("imagetools inspect", str(raised.exception))

    def test_locked_rejects_mutable_tags_and_mismatches(self) -> None:
        lock = _lock(IMAGE, "linux/amd64")
        for cli_image in ("ghcr.io/alexmill/texmini:latest", "ghcr.io/alexmill/texmini:v0.7"):
            with self.subTest(cli_image=cli_image), self.assertRaises(ContainerError) as raised:
                resolve_container_image(cli_image, None, lock, locked=True, lock_mode=False)
            self.assertIn("mutable image tag", str(raised.exception))
            self.assertEqual(raised.exception.kind, FailureKind.LOCK_DRIFT)
        with self.assertRaises(ContainerError) as raised:
            resolve_container_image(
                f"ghcr.io/alexmill/texmini@{OTHER_DIGEST}", None, lock, locked=True, lock_mode=False
            )
        self.assertEqual(raised.exception.kind, FailureKind.LOCK_DRIFT)
        with self.assertRaises(ContainerError) as raised:
            resolve_container_image(None, "linux/arm64", lock, locked=True, lock_mode=False)
        self.assertEqual(raised.exception.kind, FailureKind.LOCK_DRIFT)

    def test_locked_uses_the_lock_and_accepts_the_same_image_with_a_tag(self) -> None:
        lock = _lock(IMAGE, "linux/amd64")
        ref, platform, warnings = resolve_container_image(
            f"ghcr.io/alexmill/texmini:0.8.0@{DIGEST}", "linux/amd64", lock,
            locked=True, lock_mode=False,
        )
        self.assertEqual((ref.canonical, platform, warnings), (IMAGE, "linux/amd64", []))

    def test_unlocked_allows_tags_with_a_warning_but_lock_refuses_them(self) -> None:
        ref, platform, warnings = resolve_container_image(
            "texmini:dev", None, None, locked=False, lock_mode=False
        )
        self.assertEqual((ref.canonical, platform), ("texmini:dev", "linux/amd64"))
        self.assertIn("mutable tag", warnings[0])
        with self.assertRaises(ContainerError) as raised:
            resolve_container_image("texmini:dev", None, None, locked=False, lock_mode=True)
        self.assertIn("will not record", str(raised.exception))

    def test_cli_overrides_lock_when_not_locked_and_no_silent_default(self) -> None:
        lock = _lock(IMAGE, "linux/arm64")
        other = f"ghcr.io/alexmill/texmini@{OTHER_DIGEST}"
        ref, platform, _ = resolve_container_image(other, None, lock, locked=False, lock_mode=True)
        self.assertEqual((ref.canonical, platform), (other, "linux/amd64"))
        ref, platform, _ = resolve_container_image(None, None, lock, locked=False, lock_mode=False)
        self.assertEqual((ref.canonical, platform), (IMAGE, "linux/arm64"))
        with self.assertRaises(ContainerError) as raised:
            resolve_container_image(None, None, None, locked=False, lock_mode=False)
        self.assertEqual(raised.exception.kind, FailureKind.CONTAINER_UNAVAILABLE)


class _ProjectCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "repo"
        self.paper = self.root / "papers" / "main"
        self.paper.mkdir(parents=True)
        (self.paper / "paper.tex").write_text("\\documentclass{article}\n", encoding="utf-8")

    def plan(self, argv, *, cwd=None, environ=None, bundle=None, offline=False,
             reproducible=True, run_git=None, implied=()):
        return plan_container_run(
            argv,
            tex_file="paper.tex" if cwd is None else os.fspath(self.paper / "paper.tex"),
            image=parse_image_ref(IMAGE),
            platform="linux/amd64",
            reproducible=reproducible,
            offline=offline,
            bundle=bundle,
            implied_flags=implied,
            cwd=cwd or self.paper,
            environ=environ or {},
            source_date_epoch=_epoch,
            run_git=run_git or (lambda _d: os.fspath(self.root)),
        )


class CommandConstructionTests(_ProjectCase):
    def test_exact_docker_argv_for_a_locked_reproducible_build(self) -> None:
        plan = self.plan(["--container", "--locked", "--reproducible", "paper.tex"])
        argv = build_container_argv(DOCKER, plan, host_ids=(501, 20), selinux=False)
        self.assertEqual(
            argv,
            [
                "/usr/bin/docker", "run", "--rm", "--init", "--platform", "linux/amd64",
                "--user", "501:20",
                "--mount", f"type=bind,source={self.root},target=/work",
                "-w", "/work/papers/main",
                "-e", "TEXMINI_IN_CONTAINER=1",
                "-e", "HOME=/tmp",
                "-e", "SOURCE_DATE_EPOCH=1767225600",
                "-e", "FORCE_SOURCE_DATE=1",
                "-e", "TZ=UTC",
                "-e", f"TEXMINI_CONTAINER_IMAGE={IMAGE}",
                "-e", "TEXMINI_CONTAINER_PLATFORM=linux/amd64",
                IMAGE,
                "--locked", "--reproducible", "paper.tex",
            ],
        )

    def test_exact_podman_argv_uses_keep_id_and_selinux_label_disable(self) -> None:
        plan = self.plan(["--locked", "--container", "paper.tex"], reproducible=False)
        argv = build_container_argv(PODMAN, plan, host_ids=(1000, 1000), selinux=True)
        self.assertEqual(
            argv,
            [
                "/usr/bin/podman", "run", "--rm", "--init", "--platform", "linux/amd64",
                "--userns=keep-id",
                "--security-opt", "label=disable",
                "--mount", f"type=bind,source={self.root},target=/work",
                "-w", "/work/papers/main",
                "-e", "TEXMINI_IN_CONTAINER=1",
                "-e", "HOME=/tmp",
                "-e", f"TEXMINI_CONTAINER_IMAGE={IMAGE}",
                "-e", "TEXMINI_CONTAINER_PLATFORM=linux/amd64",
                IMAGE,
                "--locked", "paper.tex",
            ],
        )
        self.assertNotIn(":z", " ".join(argv))

    def test_user_mapping_for_rootless_docker_rootful_podman_and_windows(self) -> None:
        plan = self.plan(["paper.tex"])
        rootless_docker = ContainerEngine("docker", "docker", rootless=True)
        rootful_podman = ContainerEngine("podman", "podman", rootless=False)
        self.assertNotIn("--user", build_container_argv(rootless_docker, plan, host_ids=(5, 5), selinux=False))
        self.assertIn("--user", build_container_argv(rootful_podman, plan, host_ids=(5, 5), selinux=False))
        windows = build_container_argv(DOCKER, plan, host_ids=None, selinux=False)
        self.assertNotIn("--user", windows)
        self.assertNotIn("--userns=keep-id", windows)

    def test_platform_follows_the_plan(self) -> None:
        plan = self.plan(["paper.tex"])
        plan = container.ContainerPlan(**{**plan.__dict__, "platform": "linux/arm64"})
        argv = build_container_argv(DOCKER, plan, host_ids=None, selinux=False)
        self.assertEqual(argv[argv.index("--platform") + 1], "linux/arm64")

    def test_commas_in_paths_fall_back_to_v_and_colons_fail_cleanly(self) -> None:
        self.assertEqual(
            container._mount_args(Mount("/data/a,b", PurePosixPath("/work"))),
            ["-v", "/data/a,b:/work"],
        )
        self.assertEqual(
            container._mount_args(Mount("/data/a,b", PurePosixPath("/b"), read_only=True)),
            ["-v", "/data/a,b:/b:ro"],
        )
        with self.assertRaises(TexMiniError):
            container._mount_args(Mount("/data/a,b:c", PurePosixPath("/work")))
        self.assertEqual(
            container._mount_args(Mount("vol", PurePosixPath("/var/lib/texmini"), kind="volume")),
            ["--mount", "type=volume,source=vol,target=/var/lib/texmini"],
        )


class PlanningTests(_ProjectCase):
    def test_epoch_is_resolved_on_the_host(self) -> None:
        with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": ""}):
            plan = self._host_epoch_plan()
        env = dict(plan.env)
        # Not in a git repository and no SOURCE_DATE_EPOCH: the host's rule gives 0,
        # rather than leaving the git-less container to guess.
        self.assertEqual(env["SOURCE_DATE_EPOCH"], "0")
        with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "42"}):
            again = dict(self._host_epoch_plan().env)
        self.assertEqual(again["SOURCE_DATE_EPOCH"], "42")
        self.assertEqual((env["FORCE_SOURCE_DATE"], env["TZ"]), ("1", "UTC"))

    def _host_epoch_plan(self):
        return plan_container_run(
            ["paper.tex"],
            tex_file="paper.tex",
            image=parse_image_ref(IMAGE),
            platform="linux/amd64",
            reproducible=True,
            offline=False,
            bundle=None,
            cwd=self.paper,
            environ={},
            run_git=_no_git,
        )

    def test_environment_allowlist(self) -> None:
        host = {
            "TEXINPUTS": "/Users/me/texmf//:",
            "TEXMFHOME": "/Users/me/texmf",
            "TEXMINI_STATE_DIR": "/Users/me/state",
            "TEXMINI_TINYTEX_ROOT": "/Users/me/TinyTeX",
            "TEXMINI_PACKAGE_MAP": "/Users/me/map.json",
            "PATH": "/opt/homebrew/bin",
            "HOME": "/Users/me",
            "TEXMINI_REPOSITORY": "https://mirror.example/tlnet",
            "SOURCE_DATE_EPOCH": "99",
        }
        env = dict(self.plan(["paper.tex"], environ=host, reproducible=False).env)
        self.assertEqual(
            set(env),
            {
                "TEXMINI_IN_CONTAINER", "HOME", "SOURCE_DATE_EPOCH", "TEXMINI_REPOSITORY",
                "TEXMINI_CONTAINER_IMAGE", "TEXMINI_CONTAINER_PLATFORM",
            },
        )
        self.assertEqual(env["HOME"], "/tmp")
        self.assertEqual(env["SOURCE_DATE_EPOCH"], "99")
        self.assertEqual(env["TEXMINI_REPOSITORY"], "https://mirror.example/tlnet")
        no_repo = dict(self.plan(["paper.tex"], environ={}, reproducible=False).env)
        self.assertNotIn("TEXMINI_REPOSITORY", no_repo)
        self.assertNotIn("SOURCE_DATE_EPOCH", no_repo)

    def test_consumed_and_translated_arguments(self) -> None:
        outdir = self.paper / "build"
        plan = self.plan(
            [
                "--container", "--container-image", IMAGE, "--container-platform=linux/amd64",
                "--container-image=x", "--engine", "pdflatex",
                f"-outdir={outdir}", os.fspath(self.paper / "paper.tex"),
                "refs.bib", "-synctex=1",
            ],
            implied=("--clean",),
        )
        self.assertEqual(
            plan.texmini_args,
            (
                "--clean", "--engine", "pdflatex", "-outdir=/work/papers/main/build",
                "/work/papers/main/paper.tex", "refs.bib", "-synctex=1",
            ),
        )

    def test_paths_outside_the_mount_root_are_rejected(self) -> None:
        outside = self.root.parent / "elsewhere"
        with self.assertRaises(TexMiniError) as raised:
            self.plan([f"-outdir={outside}", "paper.tex"])
        self.assertIn("outside the project mounted", str(raised.exception))
        with self.assertRaises(TexMiniError) as raised:
            self.plan([os.fspath(self.paper / "paper.tex")], cwd=self.root.parent)
        self.assertIn("Run texMini from inside", str(raised.exception))

    def test_mount_root_is_git_toplevel_else_document_directory(self) -> None:
        git_plan = self.plan(["paper.tex"])
        self.assertEqual(git_plan.mounts[0].source, os.fspath(self.root))
        self.assertEqual(git_plan.workdir, PurePosixPath("/work/papers/main"))
        plain = self.plan(["paper.tex"], run_git=_no_git)
        self.assertEqual(plain.mounts[0].source, os.fspath(self.paper))
        self.assertEqual(plain.workdir, PurePosixPath("/work"))
        # A toplevel that does not contain the document is ignored.
        odd = self.plan(["paper.tex"], run_git=lambda _d: "/nonexistent-elsewhere")
        self.assertEqual(odd.mounts[0].source, os.fspath(self.paper))

    def test_bundle_is_mounted_read_only_without_network_or_pulls(self) -> None:
        bundle_dir = self.root.parent / "bundle-dir"
        bundle_dir.mkdir()
        bundle_tar = self.root.parent / "paper-texmini-bundle.tar"
        bundle_tar.write_bytes(b"")
        for bundle, target in ((bundle_dir, "/texmini-bundle"), (bundle_tar, "/texmini-bundle.tar")):
            with self.subTest(bundle=bundle.name):
                plan = self.plan(
                    ["--locked", "--container", "--bundle", os.fspath(bundle), "paper.tex"],
                    bundle=os.fspath(bundle), offline=True,
                )
                argv = build_container_argv(DOCKER, plan, host_ids=None, selinux=False)
                self.assertIn(
                    f"type=bind,source={bundle.resolve()},target={target},readonly", argv
                )
                self.assertIn("--pull=never", argv)
                self.assertEqual(argv[argv.index("--network") + 1], "none")
                self.assertEqual(plan.texmini_args, ("--locked", "--bundle", target, "paper.tex"))
        with self.assertRaises(TexMiniError):
            self.plan(["paper.tex"], bundle=os.fspath(self.root / "missing.tar"), offline=True)

    def test_offline_without_bundle_needs_persistent_state(self) -> None:
        with self.assertRaises(TexMiniError) as raised:
            self.plan(["--locked", "--offline", "paper.tex"], offline=True)
        self.assertIn("ephemeral", str(raised.exception))
        plan = self.plan(
            ["--locked", "--offline", "paper.tex"], offline=True,
            environ={"TEXMINI_CONTAINER_STATE": "texmini-state"},
        )
        self.assertEqual(plan.mounts[1], Mount("texmini-state", PurePosixPath("/var/lib/texmini"), kind="volume"))
        self.assertFalse(plan.network)
        state_dir = self.root.parent / "state"
        plan = self.plan(["paper.tex"], environ={"TEXMINI_CONTAINER_STATE": os.fspath(state_dir)})
        self.assertEqual(plan.mounts[1].source, os.fspath(state_dir.resolve()))
        self.assertTrue(state_dir.is_dir())
        self.assertEqual(len(self.plan(["paper.tex"], environ={"TEXMINI_CONTAINER_STATE": "ephemeral"}).mounts), 1)
        with self.assertRaises(TexMiniError):
            self.plan(["paper.tex"], environ={"TEXMINI_CONTAINER_STATE": "bad name!"})


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class EngineDetectionTests(unittest.TestCase):
    def test_missing_engine(self) -> None:
        with self.assertRaises(ContainerError) as raised:
            detect_container_engine(environ={}, which=lambda _n: None, run=lambda _a: _completed())
        self.assertEqual(raised.exception.kind, FailureKind.CONTAINER_UNAVAILABLE)
        self.assertIn("neither was found", str(raised.exception))

    def test_daemon_not_running_is_distinct(self) -> None:
        def run(args):
            if args[1] == "--version":
                return _completed(stdout="Docker version 29.8.2")
            return _completed(1, stderr="failed to connect to the docker API at unix:///x.sock\n")

        with self.assertRaises(ContainerError) as raised:
            detect_container_engine(environ={}, which=lambda n: f"/bin/{n}" if n == "docker" else None, run=run)
        message = str(raised.exception)
        self.assertEqual(raised.exception.kind, FailureKind.CONTAINER_UNAVAILABLE)
        self.assertIn("installed", message)
        self.assertIn("not responding", message)
        self.assertIn("failed to connect", message)
        self.assertNotIn("neither was found", message)

    def test_probe_timeout_is_daemon_down(self) -> None:
        def run(args):
            if args[1] == "--version":
                return _completed(stdout="Docker version 29")
            raise subprocess.TimeoutExpired(args, 15)

        with self.assertRaises(ContainerError) as raised:
            detect_container_engine(environ={}, which=lambda n: "/bin/docker", run=run)
        self.assertIn("not responding", str(raised.exception))

    def test_docker_preferred_then_podman_and_rootless_detection(self) -> None:
        def run(args):
            if args[1] == "--version":
                return _completed(stdout="Docker version 29")
            if "{{json .}}" in args:
                return _completed(stdout=json.dumps({
                    "OSType": "linux", "ServerErrors": None, "Driver": "overlay2",
                    "SecurityOptions": ["name=seccomp,profile=builtin", "name=rootless"],
                }) + "\n")
            return _completed(stdout="true\n")

        both = detect_container_engine(environ={}, which=lambda n: f"/bin/{n}", run=run)
        self.assertEqual((both.name, both.rootless), ("docker", True))
        podman = detect_container_engine(
            environ={}, which=lambda n: "/bin/podman" if n == "podman" else None, run=run
        )
        self.assertEqual((podman.name, podman.executable, podman.rootless), ("podman", "/bin/podman", True))

    def test_override_and_podman_docker_shim(self) -> None:
        calls = []

        def run(args):
            calls.append(args)
            if args[1] == "--version":
                return _completed(stdout="podman version 5.2.0")
            return _completed(stdout="false\n")

        engine = detect_container_engine(
            environ={"TEXMINI_CONTAINER_ENGINE": "docker"}, which=lambda n: "/usr/bin/docker", run=run
        )
        self.assertEqual((engine.name, engine.rootless), ("podman", False))
        self.assertIn("{{.Host.Security.Rootless}}", calls[-1])
        with self.assertRaises(ContainerError) as raised:
            detect_container_engine(environ={"TEXMINI_CONTAINER_ENGINE": "nerdctl"}, which=lambda n: n, run=run)
        self.assertIn("must be docker, podman", str(raised.exception))
        with self.assertRaises(ContainerError) as raised:
            detect_container_engine(environ={"TEXMINI_CONTAINER_ENGINE": "podman"}, which=lambda n: None, run=run)
        self.assertIn("was not found", str(raised.exception))


class RunContainerTests(unittest.TestCase):
    def _run(self, code):
        process = SimpleNamespace(wait=lambda timeout=None: code)
        errors = []
        reporter = SimpleNamespace(error=errors.append)
        with patch.object(container.subprocess, "Popen", return_value=process):
            return container.run_container(["docker", "run"], reporter), errors

    def test_exit_codes(self) -> None:
        self.assertEqual(self._run(0), (0, []))
        self.assertEqual(self._run(1), (1, []))
        self.assertEqual(self._run(130)[0], 130)
        code, errors = self._run(125)
        self.assertEqual(code, 1)
        self.assertIn("could not run the image (exit 125)", errors[0])

    def test_missing_executable(self) -> None:
        with patch.object(container.subprocess, "Popen", side_effect=FileNotFoundError("docker")):
            with self.assertRaises(ContainerError):
                container.run_container(["docker", "run"], SimpleNamespace(error=print))


class CliTests(_ProjectCase):
    def _main(self, argv, env=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        previous = Path.cwd()
        os.chdir(self.paper)
        try:
            with patch.dict(os.environ, env or {}, clear=False), redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli.main(argv)
        finally:
            os.chdir(previous)
        return code, stdout.getvalue() + stderr.getvalue()

    def test_parse_rejects_watch_and_orphan_image_flags(self) -> None:
        with self.assertRaises(TexMiniError):
            cli.parse_args(["--container", "--watch", "paper.tex"])
        with self.assertRaises(TexMiniError):
            cli.parse_args(["--container-image", IMAGE, "paper.tex"])
        with self.assertRaises(TexMiniError):
            cli.parse_args(["--container", "--container-image"])
        config = cli.parse_args(
            ["--container", "--container-image", IMAGE, "--container-platform=linux/arm64", "x.tex"]
        )
        self.assertEqual(
            (config.container, config.container_image, config.container_platform, config.latexmk_args),
            (True, IMAGE, "linux/arm64", ["x.tex"]),
        )

    def test_recursion_guard(self) -> None:
        code, output = self._main(
            ["--container", "--container-image", IMAGE, "paper.tex"],
            env={"TEXMINI_IN_CONTAINER": "1"},
        )
        self.assertEqual(code, 1)
        self.assertIn("already running inside its container", output)

    def test_end_to_end_launch_forwards_flags_and_never_forwards_container(self) -> None:
        launched = []

        def fake_run(argv, reporter):
            launched.append(argv)
            return 0

        with patch.object(container, "detect_container_engine", return_value=DOCKER), \
                patch.object(container, "run_container", side_effect=fake_run), \
                patch.object(container, "_git_toplevel", _no_git), \
                patch.object(container, "selinux_enforcing", return_value=False), \
                patch.object(container, "host_user_ids", return_value=(501, 20)):
            code, output = self._main(
                ["--container", "--container-image", IMAGE, "paper.tex"],
                env={"TEXMINI_REPRODUCIBLE": "true", "TEXMINI_ENGINE": "pdflatex",
                     "SOURCE_DATE_EPOCH": "1700000000", "TEXMINI_IN_CONTAINER": ""},
            )
        self.assertEqual(code, 0, output)
        argv = launched[0]
        self.assertNotIn("--container", argv)
        self.assertNotIn("--container-image", argv)
        self.assertEqual(argv[argv.index(IMAGE) + 1:], ["--engine", "pdflatex", "--reproducible", "paper.tex"])
        self.assertIn("SOURCE_DATE_EPOCH=1700000000", argv)
        self.assertIn("--user", argv)

    def test_locked_container_without_lock_image_fails_with_lock_drift_message(self) -> None:
        lockfile.write_lockfile(self.paper / "texmini.lock", _lock())
        with patch.object(container, "detect_container_engine") as detect:
            code, output = self._main(["--locked", "--container", "paper.tex"], env={"TEXMINI_IN_CONTAINER": ""})
        self.assertEqual(code, 1)
        self.assertIn("records none", output)
        detect.assert_not_called()

    def test_engine_missing_through_the_cli(self) -> None:
        with patch.object(container, "_git_toplevel", _no_git), \
                patch("shutil.which", return_value=None):
            code, output = self._main(
                ["--container", "--container-image", IMAGE, "paper.tex"],
                env={"TEXMINI_IN_CONTAINER": "", "TEXMINI_CONTAINER_ENGINE": ""},
            )
        self.assertEqual(code, 1)
        self.assertIn("neither was found", output)


LEGACY_LOCK = """{
  "schema_version": 1,
  "texmini_version": "0.7.0",
  "snapshot_id": "tl-2026.08",
  "repository": "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
  "tlpdb_sha256": "fb1e2d54db008dfdfe892a04432cc53e5521815e47580e2023e3a6e2ee83009c",
  "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
  "engine": "pdflatex",
  "shell_escape": false,
  "packages": [
    {
      "name": "geometry",
      "revision": 78315
    }
  ]
}
"""


class LockfileTests(unittest.TestCase):
    def test_existing_locks_serialize_byte_identically(self) -> None:
        lock = lockfile.parse_lockfile(json.loads(LEGACY_LOCK))
        self.assertIsNone(lock.container_image)
        self.assertEqual(lockfile.serialize_lockfile(lock), LEGACY_LOCK)

    def test_container_fields_round_trip_canonically(self) -> None:
        data = json.loads(LEGACY_LOCK)
        data["container_image"] = f"ghcr.io/alexmill/texmini:0.8.0@{DIGEST}"
        data["container_platform"] = "linux/amd64"
        lock = lockfile.parse_lockfile(data)
        self.assertEqual(lock.container_image, IMAGE)
        text = lockfile.serialize_lockfile(lock)
        self.assertEqual(lockfile.parse_lockfile(json.loads(text)), lock)
        self.assertIn(f'"container_image": "{IMAGE}"', text)
        self.assertLess(text.index("container_platform"), text.index("packages"))

    def test_invalid_container_fields(self) -> None:
        for extra in (
            {"container_image": "ghcr.io/alexmill/texmini:latest"},
            {"container_image": "ghcr.io/alexmill/texmini@sha256:short"},
            {"container_image": 7},
            {"container_platform": "linux/amd64"},
            {"container_image": IMAGE, "container_platform": "amd64"},
        ):
            with self.subTest(extra=extra), self.assertRaises(TexMiniError):
                lockfile.parse_lockfile({**json.loads(LEGACY_LOCK), **extra})

    def test_lock_stamping_only_inside_the_container_and_carry_forward(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "texmini.lock"
            forwarded = {"TEXMINI_CONTAINER_IMAGE": f"ghcr.io/alexmill/texmini:1@{DIGEST}",
                         "TEXMINI_CONTAINER_PLATFORM": "linux/amd64"}
            with patch.dict(os.environ, {**forwarded, "TEXMINI_IN_CONTAINER": ""}):
                self.assertEqual(lockfile.container_lock_fields(path), (None, None))
            # The environment alone (e.g. exported on a laptop) stamps nothing.
            with patch.dict(os.environ, {**forwarded, "TEXMINI_IN_CONTAINER": "1"}), \
                    patch.object(container, "in_texmini_image", return_value=False):
                self.assertEqual(lockfile.container_lock_fields(path), (None, None))
            with patch.dict(os.environ, {**forwarded, "TEXMINI_IN_CONTAINER": "1"}), \
                    patch.object(container, "in_texmini_image", return_value=True):
                self.assertEqual(lockfile.container_lock_fields(path), (IMAGE, "linux/amd64"))
            with patch.dict(os.environ, {"TEXMINI_CONTAINER_IMAGE": "texmini:dev", "TEXMINI_IN_CONTAINER": "1"}), \
                    patch.object(container, "in_texmini_image", return_value=True):
                with self.assertRaises(TexMiniError):
                    lockfile.container_lock_fields(path)
            for platform in ("darwin/arm64", "windows/amd64"):
                with self.assertRaises(TexMiniError):
                    container.parse_platform(platform)
            lockfile.write_lockfile(path, _lock(IMAGE, "linux/arm64"))
            with patch.dict(os.environ, {"TEXMINI_IN_CONTAINER": "", "TEXMINI_CONTAINER_IMAGE": ""}):
                self.assertEqual(lockfile.container_lock_fields(path), (IMAGE, "linux/arm64"))

    def test_in_container_locked_check(self) -> None:
        lock = _lock(IMAGE, "linux/amd64")
        with patch.dict(os.environ, {"TEXMINI_IN_CONTAINER": "1",
                                     "TEXMINI_CONTAINER_IMAGE": f"x.io/y@{OTHER_DIGEST}"}):
            with self.assertRaises(TexMiniError):
                lockfile.check_container_lock(lock)
        with patch.dict(os.environ, {"TEXMINI_IN_CONTAINER": "1", "TEXMINI_CONTAINER_IMAGE": IMAGE}):
            lockfile.check_container_lock(lock)
        with patch.dict(os.environ, {"TEXMINI_IN_CONTAINER": "", "TEXMINI_CONTAINER_IMAGE": f"x.io/y@{OTHER_DIGEST}"}):
            lockfile.check_container_lock(lock)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_write_lockfile_respects_umask(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "texmini.lock"
            previous = os.umask(0o022)
            try:
                lockfile.write_lockfile(path, _lock())
            finally:
                os.umask(previous)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["texmini.lock"])


if __name__ == "__main__":
    unittest.main()
