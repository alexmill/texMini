"""Live gate for --container builds with a real engine (Milestone 3).

Skipped unless TEXMINI_CONTAINER_TESTS=1 and docker answers `docker info`.

The gate needs a digest-pinned image that contains the *working tree*. Unless
TEXMINI_CONTAINER_TEST_IMAGE names one (REGISTRY/IMAGE@sha256:...), the test
builds the repository's Dockerfile for TEXMINI_CONTAINER_TEST_PLATFORM
(default linux/amd64), pushes it to a throwaway registry container bound to
127.0.0.1, and uses the registry digest. Nothing is pushed anywhere else. The
registry container and every image the test creates are removed afterwards.

Ownership: the test asserts that output files belong to the invoking user.
On macOS (Docker Desktop, OrbStack) and Windows the engine's file sharing
reports every bind-mounted file as the host user whatever uid wrote it, so
the assertion holds trivially there; it is meaningful only on a Linux host
(for example Linux CI), where a container writing as root would leave
root-owned files.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from texmini.container import parse_image_ref  # noqa: E402
ENABLED = os.environ.get("TEXMINI_CONTAINER_TESTS") == "1"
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


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(
            ["docker", "info"], capture_output=True, timeout=15, check=False
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _docker(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args], check=check, text=True,
        capture_output=capture, timeout=1800,
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(ENABLED, "set TEXMINI_CONTAINER_TESTS=1 to run live container gates")
class ContainerLiveTests(unittest.TestCase):
    image: str
    platform: str
    created_images: list[str]
    registry: str | None

    @classmethod
    def setUpClass(cls) -> None:
        if not _docker_available():
            raise unittest.SkipTest("docker is not installed or its daemon is not running")
        cls.platform = os.environ.get("TEXMINI_CONTAINER_TEST_PLATFORM", "linux/amd64")
        cls.created_images = []
        cls.registry = None
        supplied = os.environ.get("TEXMINI_CONTAINER_TEST_IMAGE", "").strip()
        if supplied:
            cls.image = supplied
            return
        try:
            cls.image = cls._build_and_pin()
        except BaseException:
            cls._cleanup()
            raise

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
            subprocess.run(["sleep", "0.5"], check=False)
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
            _docker("rmi", "-f", pinned, check=False)
        for image in reversed(cls.created_images):
            _docker("rmi", "-f", image, check=False)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._cleanup()

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="texmini-container-live-")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name).resolve()

    def texmini(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("TEXMINI_") or key in {"TEXMINI_CONTAINER_ENGINE"}
        }
        env["SOURCE_DATE_EPOCH"] = SOURCE_DATE_EPOCH
        env["PYTHONPATH"] = os.pathsep.join(
            [os.fspath(ROOT / "src"), env.get("PYTHONPATH", "")]
        ).rstrip(os.pathsep)
        result = subprocess.run(
            [sys.executable, "-c", "from texmini.cli import main; raise SystemExit(main())", *args],
            cwd=cwd, env=env, text=True, capture_output=True, timeout=1800, check=False,
        )
        return result

    def project(self, name: str, lock_text: str | None = None) -> Path:
        directory = self.work / name
        directory.mkdir(parents=True)
        (directory / "paper.tex").write_text(PAPER, encoding="utf-8")
        if lock_text is not None:
            (directory / "texmini.lock").write_text(lock_text, encoding="utf-8")
        return directory

    def assert_owned_by_invoking_user(self, directory: Path) -> None:
        if not hasattr(os, "getuid"):
            return
        for name in ("paper.pdf", "paper.log", "paper.aux", "texmini.lock"):
            path = directory / name
            if path.exists():
                # Trivially true on macOS/Windows bind mounts; meaningful on Linux.
                self.assertEqual(path.stat().st_uid, os.getuid(), name)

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
            self.assert_owned_by_invoking_user(directory)
            self.assertEqual((directory / "texmini.lock").read_text(encoding="utf-8"), lock_text)
        self.assertEqual(hashes[0], hashes[1])
        report = os.environ.get("TEXMINI_CONTAINER_TEST_REPORT")
        if report:
            Path(report).write_text(
                json.dumps({"image": self.image, "platform": self.platform,
                            "pdf_sha256": hashes[0]}, indent=2) + "\n",
                encoding="utf-8",
            )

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
        user = [] if not hasattr(os, "getuid") else ["--user", f"{os.getuid()}:{os.getgid()}"]
        created = _docker(
            "run", "--rm", "--init", "--platform", self.platform, *user,
            "--mount", f"type=bind,source={bundled},target=/work", "-w", "/work",
            self.image, "bundle", "paper.tex", "-o", "paper-bundle.tar",
            check=False,
        )
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        result = self.texmini(
            bundled, "--locked", "--reproducible", "--container", "--verbose",
            "--bundle", "paper-bundle.tar", "paper.tex",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("--network none", result.stdout)
        self.assertIn("type=bind,source=" + os.fspath(bundled / "paper-bundle.tar")
                      + ",target=/texmini-bundle.tar,readonly", result.stdout)
        self.assertEqual(_sha256(bundled / "paper.pdf"), hashes[0])
        self.assert_owned_by_invoking_user(bundled)


if __name__ == "__main__":
    unittest.main()
