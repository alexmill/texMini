"""Live gate for --container builds with a real engine (Milestone 3, 0.7.2).

Skipped unless TEXMINI_CONTAINER_TESTS=1 and the engine answers its readiness
probe. The engine is TEXMINI_CONTAINER_ENGINE (docker, podman, or container
for Apple's container on macOS), default docker; texMini selects it the same
way.

The gate needs a digest-pinned image that contains the *working tree*. Unless
TEXMINI_CONTAINER_TEST_IMAGE names one (REGISTRY/IMAGE@sha256:...), the test
builds the repository's Dockerfile with docker for
TEXMINI_CONTAINER_TEST_PLATFORM (default linux/amd64), pushes it to a
throwaway registry container bound to 127.0.0.1, and uses the registry
digest. Nothing is pushed anywhere else. The registry container and every
image the test creates are removed afterwards. Apple's container cannot build
or push the working tree here, so with it TEXMINI_CONTAINER_TEST_IMAGE is
required; an image on a plain-HTTP registry at 127.0.0.1/localhost is pulled
into the engine's store first (podman --tls-verify=false, Apple --scheme http).

Ownership: the image's entrypoint drops to the owner of /work whatever --user
says, so the PDF's owner cannot show whether texMini's user mapping works.
The ownership test therefore runs the exact mapping texMini chooses with the
entrypoint bypassed (`touch /work/owner-probe`) and checks that the file
belongs to the invoking user. With TEXMINI_CONTAINER_TEST_ROOT_CONTROL=1 (set
by CI for rootful Docker on Linux) a control without the mapping must produce
a root-owned file, which shows the probe can tell the difference. It is
opt-in because legitimate hosts write as another uid without the mapping
(Docker Desktop for Linux, dockerd with userns-remap, rootless engines, and
macOS and Windows engines, which present bind-mounted files as the host user).

TEXMINI_CONTAINER_TEST_REPORT=PATH writes a JSON summary (engine, platform,
image, image_digest, pdf_sha256, bundle_pdf_sha256, signal timing).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from texmini import container  # noqa: E402
from texmini.container import parse_image_ref  # noqa: E402

ENABLED = os.environ.get("TEXMINI_CONTAINER_TESTS") == "1"
ROOT_CONTROL = os.environ.get("TEXMINI_CONTAINER_TEST_ROOT_CONTROL") == "1"
ENGINE = os.environ.get("TEXMINI_CONTAINER_ENGINE", "").strip() or "docker"
ENGINE_NAME = container._engine_name(ENGINE) or ENGINE
REGISTRY_IMAGE = (
    "registry@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
)
SOURCE_DATE_EPOCH = "1700000000"
PAPER = r"""\documentclass{article}
\usepackage{geometry}
\usepackage{lipsum}
\begin{document}
Container gate. \lipsum[1]
\end{document}
"""
# Loops until interrupted (TeX checks for interrupts in \loop, unlike \def\x{\x}\x).
LOOP = r"""\documentclass{article}
\begin{document}
\newcount\n
\loop\advance\n by 1 \ifnum\n>0 \repeat
\end{document}
"""
SIGNAL_EXIT_LIMIT_SECONDS = 15


def _run(args: list[str], *, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=check, text=True, capture_output=capture, timeout=1800)


def _docker(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    """docker itself: only used to build and publish the working-tree image."""
    return _run(["docker", *args], check=check, capture=capture)


def _engine(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return _run([ENGINE, *args], check=check)


def _engine_available() -> bool:
    if shutil.which(ENGINE) is None:
        return False
    probe = ["system", "status", "--format", "json"] if ENGINE_NAME == "container" else ["info"]
    try:
        return subprocess.run(
            [ENGINE, *probe], capture_output=True, timeout=15, check=False
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=15,
                              check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _running_containers() -> set[str]:
    if ENGINE_NAME == "container":
        output = _engine("list", "--quiet", check=False).stdout
    else:
        output = _engine("ps", "--quiet", "--no-trunc", check=False).stdout
    return {line.strip() for line in output.splitlines() if line.strip()}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _local_plain_http(image: str) -> bool:
    return image.split("/", 1)[0].split(":", 1)[0] in {"127.0.0.1", "localhost"}


@unittest.skipUnless(ENABLED, "set TEXMINI_CONTAINER_TESTS=1 to run live container gates")
class ContainerLiveTests(unittest.TestCase):
    image: str
    platform: str
    created_images: list[str]
    registry: str | None
    report: dict

    @classmethod
    def setUpClass(cls) -> None:
        if not _engine_available():
            raise unittest.SkipTest(f"{ENGINE} is not installed or not running")
        cls.platform = os.environ.get("TEXMINI_CONTAINER_TEST_PLATFORM", "linux/amd64")
        cls.created_images = []
        cls.registry = None
        cls.report = {}
        supplied = os.environ.get("TEXMINI_CONTAINER_TEST_IMAGE", "").strip()
        if supplied:
            cls.image = supplied
        elif ENGINE_NAME == "container":
            raise unittest.SkipTest(
                "Apple's container needs TEXMINI_CONTAINER_TEST_IMAGE=REGISTRY/IMAGE@sha256:..."
            )
        elif not _docker_available():
            raise unittest.SkipTest("building the working-tree image needs docker")
        else:
            try:
                cls.image = cls._build_and_pin()
            except BaseException:
                cls._cleanup()
                raise
        try:
            cls._load_into_engine()
        except BaseException:
            cls._cleanup()
            raise
        cls._write_report(engine=ENGINE_NAME, platform=cls.platform, image=cls.image,
                          image_digest=parse_image_ref(cls.image).digest)

    @classmethod
    def _load_into_engine(cls) -> None:
        """Pull a plain-HTTP local-registry image into a non-docker engine's store."""
        if not _local_plain_http(cls.image):
            return
        if ENGINE_NAME == "podman":
            _engine("pull", "--tls-verify=false", "--platform", cls.platform, cls.image)
        elif ENGINE_NAME == "container":
            _engine("image", "pull", "--scheme", "http", "--progress", "none",
                    "--platform", cls.platform, cls.image)

    @classmethod
    def _build_and_pin(cls) -> str:
        token = uuid.uuid4().hex[:12]
        local = f"texmini-container-live:{token}"
        _docker("build", "--platform", cls.platform, "-t", local, os.fspath(ROOT), capture=False)
        cls.created_images.append(local)
        cls.registry = f"texmini-live-registry-{token}"
        if _docker("image", "inspect", REGISTRY_IMAGE, check=False).returncode != 0:
            cls.created_images.append(REGISTRY_IMAGE)  # pulled by this test: remove it after
        _docker("run", "-d", "--name", cls.registry, "-p", "127.0.0.1::5000", REGISTRY_IMAGE)
        port = _docker("port", cls.registry, "5000/tcp").stdout.strip().splitlines()[0].rsplit(":", 1)[1]
        remote = f"127.0.0.1:{port}/texmini-container-live:{token}"
        _docker("tag", local, remote)
        cls.created_images.append(remote)
        for _attempt in range(20):
            if _docker("push", remote, check=False).returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise AssertionError("could not push to the throwaway 127.0.0.1 registry")
        digests = json.loads(
            _docker("image", "inspect", remote, "--format", "{{json .RepoDigests}}").stdout
        )
        pinned = [d for d in digests if d.startswith(f"127.0.0.1:{port}/")]
        if not pinned:
            raise AssertionError(f"no registry digest recorded for {remote}: {digests}")
        return pinned[0]

    @classmethod
    def _cleanup(cls) -> None:
        if cls.registry:
            _docker("rm", "-fv", cls.registry, check=False)
        pinned = getattr(cls, "image", None)
        if cls.registry and pinned:
            if ENGINE_NAME == "docker":
                _docker("rmi", "-f", pinned, check=False)
            elif ENGINE_NAME == "podman":
                _engine("rmi", "-f", pinned, check=False)
        for image in reversed(cls.created_images):
            _docker("rmi", "-f", image, check=False)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._cleanup()

    @classmethod
    def _write_report(cls, **fields) -> None:
        cls.report.update(fields)
        path = os.environ.get("TEXMINI_CONTAINER_TEST_REPORT")
        if path:
            Path(path).write_text(json.dumps(cls.report, indent=2, sort_keys=True) + "\n",
                                  encoding="utf-8")

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="texmini-container-live-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()

    def _env(self) -> dict[str, str]:
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("TEXMINI_") or key in {"TEXMINI_CONTAINER_ENGINE"}
        }
        env["SOURCE_DATE_EPOCH"] = SOURCE_DATE_EPOCH
        env["PYTHONPATH"] = os.pathsep.join(
            [os.fspath(ROOT / "src"), env.get("PYTHONPATH", "")]
        ).rstrip(os.pathsep)
        return env

    def _texmini_argv(self, *args: str) -> list[str]:
        # SIGINT is set explicitly: a runner that ignores it (a background job)
        # would otherwise pass that on, and texMini respects an ignored SIGINT.
        code = (
            "import signal; signal.signal(signal.SIGINT, signal.default_int_handler); "
            "from texmini.cli import main; raise SystemExit(main())"
        )
        return [sys.executable, "-c", code, *args]

    def texmini(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            self._texmini_argv(*args), cwd=cwd, env=self._env(), text=True,
            capture_output=True, timeout=1800, check=False,
        )

    def project(self, name: str, lock_text: str | None = None, source: str = PAPER) -> Path:
        directory = self.work / name
        directory.mkdir(parents=True)
        (directory / "paper.tex").write_text(source, encoding="utf-8")
        if lock_text is not None:
            (directory / "texmini.lock").write_text(lock_text, encoding="utf-8")
        return directory

    def engine_argv(self, directory: Path, args: list[str], *, user_mapping: bool = True,
                    entrypoint: str | None = None) -> list[str]:
        """The argv texMini itself would run (same engine, mapping, mounts) for ``args``."""
        engine = container.detect_container_engine()
        plan = container.plan_container_run(
            ["paper.tex"], tex_file="paper.tex", image=parse_image_ref(self.image),
            platform=self.platform, reproducible=False, offline=False, bundle=None,
            cwd=directory, environ={}, run_git=lambda _d: None,
        )
        plan = container.ContainerPlan(**{**plan.__dict__, "texmini_args": tuple(args)})
        argv = container.build_container_argv(
            engine, plan, host_ids=container.host_user_ids() if user_mapping else None,
            selinux=container.selinux_enforcing(),
        )
        if entrypoint is not None:
            at = argv.index(plan.image)
            argv[at:at] = ["--entrypoint", entrypoint]
        return argv

    def test_locked_reproducible_container_builds_are_byte_identical(self) -> None:
        first = self.project("lock")
        result = self.texmini(
            first, "--lock", "--container", "--container-image", self.image,
            "--container-platform", self.platform, "paper.tex",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lock = json.loads((first / "texmini.lock").read_text(encoding="utf-8"))
        self.assertEqual(lock["container_image"], parse_image_ref(self.image).canonical)
        self.assertEqual(lock["container_platform"], self.platform)
        self.assertIn("lipsum", [package["name"] for package in lock["packages"]])
        self.assertEqual((first / "texmini.lock").stat().st_mode & 0o044, 0o044)
        lock_text = (first / "texmini.lock").read_text(encoding="utf-8")

        hashes = []
        for name in ("alpha", "beta/nested/deeper"):
            directory = self.project(name, lock_text)
            result = self.texmini(directory, "--locked", "--reproducible", "--container", "paper.tex")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            hashes.append(_sha256(directory / "paper.pdf"))
            self.assertEqual((directory / "texmini.lock").read_text(encoding="utf-8"), lock_text)
        self.assertEqual(hashes[0], hashes[1])
        self._write_report(pdf_sha256=hashes[0])

        # A tag-only image is refused before any container starts.
        result = self.texmini(
            self.work / "alpha", "--locked", "--container",
            "--container-image", "texmini-container-live:latest", "paper.tex",
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("mutable image tag", result.stdout + result.stderr)

        # --bundle: build the archival bundle inside the image (never with the
        # host's ~/.texmini), then build from it with --network none.
        bundled = self.project("bundled", lock_text)
        created = _run(
            self.engine_argv(bundled, ["bundle", "paper.tex", "-o", "paper-bundle.tar"]),
            check=False,
        )
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        result = self.texmini(
            bundled, "--locked", "--reproducible", "--container", "--verbose",
            "--bundle", "paper-bundle.tar", "paper.tex",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("--network none", result.stdout)
        spec = container.ENGINE_SPECS[container.detect_container_engine().name]
        if spec.file_mount == "staged-dir":
            # Staged into a private directory, mounted read-only (stage_file_mounts).
            self.assertIn(",target=/texmini-bundle,readonly", result.stdout)
            self.assertIn("--bundle /texmini-bundle/paper-bundle.tar", result.stdout)
        else:
            mount = container._mount_args(
                container.Mount(os.fspath(bundled / "paper-bundle.tar"),
                                PurePosixPath("/texmini-bundle.tar"), read_only=True, file=True),
                spec,
            )
            self.assertIn(" ".join(mount), result.stdout)
        bundle_hash = _sha256(bundled / "paper.pdf")
        self.assertEqual(bundle_hash, hashes[0])
        self._write_report(bundle_pdf_sha256=bundle_hash)

    def test_user_mapping_writes_files_as_the_invoking_user(self) -> None:
        if not hasattr(os, "getuid"):
            self.skipTest("Windows engines map ownership in their VM")
        directory = self.project("owner")
        probe = directory / "owner-probe"
        result = _run(self.engine_argv(directory, ["/work/owner-probe"], entrypoint="touch"),
                      check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(probe.stat().st_uid, os.getuid())
        if not ROOT_CONTROL:
            return  # the control below needs a host known to keep container root as uid 0
        probe.unlink()
        control = _run(self.engine_argv(directory, ["/work/owner-probe"], entrypoint="touch",
                                        user_mapping=False), check=False)
        self.assertEqual(control.returncode, 0, control.stdout + control.stderr)
        self.assertEqual(probe.stat().st_uid, 0, "control without the mapping should be root-owned")
        self._write_report(root_control=True)

    @unittest.skipIf(os.name == "nt", "signals to a single PID are POSIX")
    def test_sigint_stops_the_build_and_its_container(self) -> None:
        directory = self.project("loop", source=LOOP)
        before = _running_containers()
        process = subprocess.Popen(
            self._texmini_argv("--container", "--container-image", self.image,
                               "--container-platform", self.platform, "paper.tex"),
            cwd=directory, env=self._env(), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 300
            started = set()
            while time.monotonic() < deadline and process.poll() is None:
                started = _running_containers() - before
                if started:
                    break
                time.sleep(0.5)
            self.assertTrue(started, "the looping build's container never started")
            time.sleep(8)  # let TeX enter the loop
            self.assertIsNone(process.poll(), "the looping build ended by itself")
            signalled = time.monotonic()
            os.kill(process.pid, signal.SIGINT)  # texMini's PID only, not its group
            output, _ = process.communicate(timeout=SIGNAL_EXIT_LIMIT_SECONDS)
            elapsed = time.monotonic() - signalled
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        self.assertEqual(process.returncode, 130, output)
        self.assertLess(elapsed, SIGNAL_EXIT_LIMIT_SECONDS)
        time.sleep(2)
        self.assertEqual(_running_containers() & started, set(), "a container was left running")
        self._write_report(sigint_exit_seconds=round(elapsed, 2))


if __name__ == "__main__":
    unittest.main()
