"""Opt-in container builds (``--container``) with digest-pinned Linux images.

The host side of ``texmini --container`` only plans and launches a container;
the build itself runs in the texMini inside the image. The steps are:

1. resolve the image and platform (CLI, then texmini.lock; only linux/amd64
   and linux/arm64);
2. ``plan_container_run``: a pure ``ContainerPlan`` (mounts, environment,
   forwarded arguments; Windows paths converted, UNC roots refused);
3. ``detect_container_engine``: select (``TEXMINI_CONTAINER_ENGINE``, else
   docker, podman, then Apple's ``container`` on macOS), host gate, identity,
   readiness probe;
4. ``stage_file_mounts`` (engines that mount only directories: the bundle
   tarball goes into a private read-only directory) and ``check_plan``:
   refuse what the engine cannot express (for example named volumes on
   Apple ``container``);
5. ``prepare_image``: engine-specific image preparation that never substitutes
   another platform (Apple: explicit pull, or an exact local presence check
   when pulling is not allowed; Docker's classic store: refuse a digest held
   locally for another platform);
6. ``build_container_argv``: the argv, driven only by the engine's declarative
   ``EngineSpec`` (no per-engine branches);
7. ``run_engine``: run it, forwarding termination signals.

The project is always mounted at ``/work`` so absolute in-container paths do
not depend on where the project lives on the host. Inside the image,
``check_container_platform`` compares the platform the host required with the
machine the container actually runs on, so an engine that ignores the platform
request cannot silently build for another architecture.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Callable, Mapping, Sequence

from .model import FailureKind, ProjectLock, TexMiniError

CONTAINER_WORKDIR = PurePosixPath("/work")
CONTAINER_STATE_DIR = PurePosixPath("/var/lib/texmini")
CONTAINER_BUNDLE_DIR = PurePosixPath("/texmini-bundle")
CONTAINER_BUNDLE_FILE = PurePosixPath("/texmini-bundle.tar")
DEFAULT_CONTAINER_PLATFORM = "linux/amd64"
IN_CONTAINER_ENV = "TEXMINI_IN_CONTAINER"
IMAGE_ENV = "TEXMINI_CONTAINER_IMAGE"
PLATFORM_ENV = "TEXMINI_CONTAINER_PLATFORM"
ENGINE_ENV = "TEXMINI_CONTAINER_ENGINE"
STATE_ENV = "TEXMINI_CONTAINER_STATE"
ENGINES = ("docker", "podman", "container")
# Baked into texMini's image by the Dockerfile (root-owned, read-only). Together
# with Linux and TEXMINI_IN_CONTAINER=1 it is the evidence required before a
# build records a container image in texmini.lock or a receipt.
IMAGE_MARKER = Path("/etc/texmini/container-image")
EPOCH_PATTERN = re.compile(r"[0-9]{1,12}")
PROBE_TIMEOUT_SECONDS = 15
# Exit statuses docker and podman use when they cannot create or start the container.
ENGINE_FAILURE_CODES = {125, 126, 127}
# Apple's `container` passes 125-127 through from the container process and
# reports its own argument errors as 64 (EX_USAGE).
APPLE_ENGINE_FAILURE_CODES = {64}
APPLE_MIN_CLI_VERSION = (1, 8, 0)
APPLE_MIN_MACOS = 26
# The in-image texMini exits with this status when the container does not run
# on the platform the host required (EX_CONFIG in sysexits.h; latexmk uses
# 10-20, texmini verify 0-3, the engines 64 and 125-127). It is reserved: any
# other build failure that would exit 78 (a latexmkrc's `exit 78` passed
# through) exits 1 instead (``build.report_build_result``). The host still
# cannot tell an older image's 78 apart, so nothing is softened on it.
EXIT_CONTAINER_PLATFORM = 78
# Grace periods after Ctrl-C: SIGINT to the engine CLI, then SIGTERM, then kill.
INTERRUPT_GRACE_SECONDS = (5.0, 10.0)

_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_PATH_COMPONENT = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*$")
_DOMAIN = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*"
    r"(?::[0-9]+)?$"
)
_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_PLATFORM = re.compile(r"^[a-z0-9]+/[a-z0-9_]+(?:/[a-z0-9]+)?$")
_VOLUME_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_OPTION_VALUE = re.compile(r"^(-{1,2}[A-Za-z][A-Za-z0-9_-]*=)(.+)$")


class ContainerError(TexMiniError):
    """A container build could not be planned or started.

    ``kind`` is ``FailureKind.CONTAINER_UNAVAILABLE`` for engine problems,
    ``FailureKind.LOCK_DRIFT`` when the requested image contradicts the lock,
    and ``FailureKind.CONTAINER_PLATFORM`` when, inside the image, the
    container turns out to run another platform than the host required.
    """

    def __init__(self, message: str, kind: FailureKind = FailureKind.CONTAINER_UNAVAILABLE) -> None:
        super().__init__(message)
        self.kind = kind


# ---------------------------------------------------------------------------
# Image references


@dataclass(frozen=True)
class ImageRef:
    name: str
    tag: str | None
    digest: str | None

    @property
    def pinned(self) -> bool:
        return self.digest is not None

    @property
    def canonical(self) -> str:
        """Digest-pinned refs drop the (ignored, possibly misleading) tag."""
        if self.digest is not None:
            return f"{self.name}@{self.digest}"
        return f"{self.name}:{self.tag}" if self.tag else self.name


def parse_image_ref(value: str) -> ImageRef:
    """Parse ``[registry[:port]/]path[:tag][@sha256:<64 hex>]``."""

    def invalid(detail: str) -> TexMiniError:
        return TexMiniError(f"Error: Invalid container image reference {value!r}: {detail}.")

    if not isinstance(value, str) or not value or value != value.strip():
        raise invalid("expected a non-empty reference without surrounding whitespace")
    remainder, digest = value, None
    if "@" in remainder:
        remainder, digest = remainder.split("@", 1)
        if _DIGEST.fullmatch(digest) is None:
            raise invalid("the digest must be sha256: followed by 64 lowercase hexadecimal digits")
    tag = None
    last_slash = remainder.rfind("/")
    colon = remainder.rfind(":")
    if colon > last_slash:
        remainder, tag = remainder[:colon], remainder[colon + 1:]
        if _TAG.fullmatch(tag) is None:
            raise invalid(f"invalid tag {tag!r}")
    components = remainder.split("/")
    domain = None
    if len(components) > 1 and (
        "." in components[0] or ":" in components[0] or components[0] == "localhost"
    ):
        domain = components.pop(0)
        if _DOMAIN.fullmatch(domain) is None:
            raise invalid(f"invalid registry {domain!r}")
    if not components or any(_PATH_COMPONENT.fullmatch(part) is None for part in components):
        raise invalid("repository path components must be lowercase letters, digits, and separators")
    name = "/".join(([domain] if domain else []) + components)
    if len(name) > 255:
        raise invalid("the repository name is longer than 255 characters")
    return ImageRef(name=name, tag=tag, digest=digest)


def parse_platform(value: str) -> str:
    if (
        not isinstance(value, str)
        or _PLATFORM.fullmatch(value) is None
        or not value.startswith("linux/")
    ):
        raise TexMiniError(
            f"Error: Invalid container platform {value!r}; expected a Linux OS/ARCH "
            "such as linux/amd64."
        )
    return value


# texMini's image exists only for these (TinyTeX has no other Linux runtime it
# installs), and the in-image platform self-check knows only their machines.
SUPPORTED_CONTAINER_PLATFORMS = ("linux/amd64", "linux/arm64")


def require_supported_platform(platform: str) -> str:
    """Refuse, on the host, a container platform texMini's image cannot run.

    ``parse_platform`` only checks the syntax (a lockfile with another value
    still loads for native builds). ``linux/arm64/v8`` is ``linux/arm64``.
    """
    if normalize_platform(platform) not in SUPPORTED_CONTAINER_PLATFORMS:
        raise TexMiniError(
            f"Error: Container platform {platform} is not supported: texMini container "
            "builds support linux/amd64 and linux/arm64."
        )
    return platform


def resolve_container_image(
    cli_image: str | None,
    cli_platform: str | None,
    lock: ProjectLock | None,
    *,
    locked: bool,
    lock_mode: bool,
) -> tuple[ImageRef, str, list[str]]:
    """Choose the image and platform: CLI, then texmini.lock; never a silent default.

    Returns the image, the platform, and warnings to show the user.
    """
    warnings: list[str] = []
    cli_ref = parse_image_ref(cli_image) if cli_image is not None else None
    platform = parse_platform(cli_platform) if cli_platform is not None else None
    lock_image = lock.container_image if lock is not None else None
    lock_platform = lock.container_platform if lock is not None else None
    record_hint = (
        "Record one with `texmini --lock --container --container-image "
        "REGISTRY/IMAGE@sha256:<digest> document.tex`; find a tag's digest with "
        "`docker buildx imagetools inspect REGISTRY/IMAGE:TAG`."
    )

    if locked:
        if lock_image is None:
            raise ContainerError(
                "Error: --locked --container requires a digest-pinned container_image "
                f"in texmini.lock, and it records none. {record_hint}",
                FailureKind.LOCK_DRIFT,
            )
        if cli_ref is not None and not cli_ref.pinned:
            raise ContainerError(
                f"Error: --locked --container rejects the mutable image tag {cli_image!r}; "
                "locked builds run only the digest recorded in texmini.lock.",
                FailureKind.LOCK_DRIFT,
            )
        if cli_ref is not None and cli_ref.canonical != lock_image:
            raise ContainerError(
                f"Error: --container-image {cli_ref.canonical} conflicts with texmini.lock "
                f"container_image {lock_image}. Re-lock with --lock to change the image.",
                FailureKind.LOCK_DRIFT,
            )
        effective_lock_platform = lock_platform or DEFAULT_CONTAINER_PLATFORM
        if platform is not None and platform != effective_lock_platform:
            raise ContainerError(
                f"Error: --container-platform {platform} conflicts with texmini.lock "
                f"container_platform {effective_lock_platform}.",
                FailureKind.LOCK_DRIFT,
            )
        require_supported_platform(effective_lock_platform)
        return parse_image_ref(lock_image), effective_lock_platform, warnings

    ref = cli_ref or (parse_image_ref(lock_image) if lock_image is not None else None)
    if ref is None:
        raise ContainerError(
            "Error: --container needs a container image: pass --container-image "
            f"REGISTRY/IMAGE@sha256:<digest>, or record one in texmini.lock. {record_hint}"
        )
    if cli_ref is None:
        platform = platform or lock_platform
    platform = require_supported_platform(platform or DEFAULT_CONTAINER_PLATFORM)
    if not ref.pinned:
        if lock_mode:
            raise ContainerError(
                f"Error: --lock --container will not record the mutable image tag "
                f"{ref.canonical!r} in texmini.lock. Resolve it to a digest first: "
                f"`docker buildx imagetools inspect {ref.canonical}`, then pass "
                f"--container-image {ref.name}@sha256:<digest>."
            )
        warnings.append(
            f"Warning: Container image {ref.canonical} is a mutable tag; the build is not "
            "pinned. Use a @sha256 digest for reproducible builds."
        )
    return ref, platform, warnings


# ---------------------------------------------------------------------------
# Engine detection


@dataclass(frozen=True)
class HostInfo:
    """The host OS facts engine selection depends on (injectable for tests)."""

    system: str  # "darwin", "linux", "windows", or another sys.platform value
    machine: str  # normalized: "arm64", "x86_64", ...
    macos_version: tuple[int, ...] | None = None


def _version_tuple(text: str) -> tuple[int, ...] | None:
    match = re.match(r"^\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?", text or "")
    if match is None:
        return None
    return tuple(int(part) for part in match.groups() if part is not None)


def current_host() -> HostInfo:
    import platform as _platform

    machine = _platform.machine().lower()
    machine = {"aarch64": "arm64", "amd64": "x86_64"}.get(machine, machine)
    if sys.platform == "darwin":
        return HostInfo("darwin", machine, _version_tuple(_platform.mac_ver()[0]))
    if os.name == "nt":
        return HostInfo("windows", machine)
    if sys.platform.startswith("linux"):
        return HostInfo("linux", machine)
    return HostInfo(sys.platform, machine)


@dataclass(frozen=True)
class ProbeResult:
    rootless: bool
    image_store: str | None = None  # docker: "containerd", "classic", or None (unknown)


@dataclass(frozen=True)
class EngineSpec:
    """Everything texMini needs to know to drive one engine CLI.

    ``build_container_argv`` reads only these fields; there are no per-engine
    branches. Field meanings:

    * ``host_systems``: hosts the engine may be used on (None: any). Auto
      detection never considers an engine on another host.
    * ``identity``: argv suffix whose output ``parse_identity`` checks; it may
      return another engine's name (the podman-docker shim) or raise.
    * ``probe`` / ``parse_probe``: readiness probe; raises when not ready.
    * ``platform_flag``: the run option that selects the image platform. None
      means the engine has no such option, and only the in-image platform
      self-check (``check_container_platform``) protects the build.
    * ``never_pull``: how ``--bundle``/``--offline`` runs avoid pulls: "flag"
      (``--pull=never``) or "presence" (``prepare_image`` checks that the exact
      platform variant is local; the engine has no never-pull option).
    * ``pull_step``: argv template run before a run that may pull.
    * ``user_mapping_rootful`` / ``user_mapping_rootless``: "user"
      (``--user UID:GID``), "keep-id" (``--userns=keep-id``), or "none".
    * ``file_mount``: how a single file (the bundle tarball) is mounted:
      "mount" (``--mount type=bind`` on the file, ``-v`` for paths ``--mount``
      cannot express) or "staged-dir" (``stage_file_mounts`` links or copies
      the file into a fresh private directory outside the project, which is
      mounted read-only as a directory and removed after the run).
    * ``failure_codes``: exit statuses that mean the engine failed itself.
    """

    name: str
    display: str
    executables: tuple[str, ...]
    probe: tuple[str, ...]
    parse_probe: Callable[[subprocess.CompletedProcess, "EngineSpec", str], ProbeResult]
    start_hint: str
    host_systems: frozenset[str] | None = None
    host_machines: frozenset[str] | None = None
    min_macos: int | None = None
    identity: tuple[str, ...] | None = None
    parse_identity: Callable[[subprocess.CompletedProcess | None, str], str] | None = None
    run_prefix: tuple[str, ...] = ("run", "--rm", "--init")
    run_extra: tuple[str, ...] = ()
    platform_flag: str | None = "--platform"
    never_pull: str = "flag"
    pull_step: tuple[str, ...] | None = None
    user_mapping_rootful: str = "user"
    user_mapping_rootless: str = "none"
    selinux_flag: tuple[str, ...] = ()
    file_mount: str = "mount"
    named_volumes: bool = True
    failure_codes: frozenset[int] = field(default_factory=lambda: frozenset(ENGINE_FAILURE_CODES))

    def user_mapping(self, rootless: bool) -> str:
        return self.user_mapping_rootless if rootless else self.user_mapping_rootful


def _first_line(text: str | None) -> str:
    return next((line.strip() for line in (text or "").splitlines() if line.strip()), "")


def _not_running(spec: EngineSpec, executable: str, detail: str) -> ContainerError:
    shown = f" ({detail})" if detail else ""
    return ContainerError(
        f"Error: {spec.name} is installed ({executable}) but its daemon is not responding{shown}. "
        f"{spec.start_hint}"
    )


def _docker_identity(result: subprocess.CompletedProcess | None, _executable: str) -> str:
    # The podman-docker shim answers to `docker` but takes podman's flags.
    if result is not None and (result.stdout or "").lower().startswith("podman"):
        return "podman"
    return "docker"


_CLASSIC_GRAPH_DRIVERS = frozenset(
    {"overlay2", "fuse-overlayfs", "btrfs", "zfs", "vfs", "devicemapper", "aufs", "windowsfilter"}
)


def docker_image_store(info: Mapping[str, object]) -> str | None:
    """"containerd" or "classic" from `docker info` JSON; None if it cannot tell.

    The containerd image store reports ``["driver-type",
    "io.containerd.snapshotter.v1"]`` in DriverStatus (checked on Docker
    29.10.2); the classic store reports a graph driver such as overlay2 and
    no driver-type (Docker 29.8.2, OrbStack). Anything else, such as a docker
    CLI talking to podman's API socket, is unknown.
    """
    status = info.get("DriverStatus") or []
    if isinstance(status, list):
        for entry in status:
            if (
                isinstance(entry, (list, tuple))
                and len(entry) == 2
                and entry[0] == "driver-type"
                and str(entry[1]).startswith("io.containerd.snapshotter")
            ):
                return "containerd"
    if info.get("Driver") in _CLASSIC_GRAPH_DRIVERS:
        return "classic"
    return None


def _parse_docker_info(result: subprocess.CompletedProcess, spec: EngineSpec, executable: str) -> ProbeResult:
    if result.returncode != 0:
        raise _not_running(spec, executable, _first_line(result.stderr))
    try:
        info = json.loads(result.stdout or "")
    except ValueError:
        info = None
    if not isinstance(info, dict):
        raise _not_running(spec, executable, "unreadable `docker info` output")
    errors = info.get("ServerErrors") or []
    if errors:
        detail = "; ".join(str(error) for error in errors) if isinstance(errors, list) else str(errors)
        raise _not_running(spec, executable, detail)
    os_type = str(info.get("OSType") or "").lower()
    if os_type == "windows":
        raise ContainerError(
            "Error: Docker is running Windows containers; switch Docker Desktop to Linux "
            "containers (right-click the Docker icon > Switch to Linux containers), then retry."
        )
    if os_type != "linux":
        raise _not_running(spec, executable, f"unexpected daemon OSType {os_type or 'missing'!r}")
    options = info.get("SecurityOptions") or []
    rootless = isinstance(options, list) and any("rootless" in str(option) for option in options)
    return ProbeResult(rootless=rootless, image_store=docker_image_store(info))


def _parse_podman_rootless(result: subprocess.CompletedProcess, spec: EngineSpec, executable: str) -> ProbeResult:
    if result.returncode != 0:
        raise _not_running(spec, executable, _first_line(result.stderr))
    return ProbeResult(rootless=(result.stdout or "").strip().lower() == "true")


_APPLE_VERSION = re.compile(r"^container CLI version (\d+)\.(\d+)\.(\d+)\b")


def _apple_identity(result: subprocess.CompletedProcess | None, executable: str) -> str:
    output = (result.stdout or "").strip() if result is not None else ""
    match = _APPLE_VERSION.match(output)
    if result is None or result.returncode != 0 or match is None:
        raise ContainerError(
            f"Error: {executable} is not Apple's container CLI (`{executable} --version` "
            f"printed {_first_line(output) or 'nothing'!r}). texMini drives only Apple's "
            "`container` (https://github.com/apple/container); set TEXMINI_CONTAINER_ENGINE "
            "to docker or podman, or to the path of Apple's `container`."
        )
    version = tuple(int(part) for part in match.groups())
    if version < APPLE_MIN_CLI_VERSION:
        minimum = ".".join(str(part) for part in APPLE_MIN_CLI_VERSION)
        raise ContainerError(
            f"Error: Apple's container {'.'.join(map(str, version))} ({executable}) is too old; "
            f"texMini needs {minimum} or later. Upgrade it (`brew upgrade container`)."
        )
    return "container"


def _parse_apple_status(result: subprocess.CompletedProcess, spec: EngineSpec, executable: str) -> ProbeResult:
    try:
        status = json.loads(result.stdout or "").get("status")
    except (ValueError, AttributeError):
        status = None
    if result.returncode != 0 or status != "running":
        shown = f" (status: {status})" if isinstance(status, str) else ""
        raise ContainerError(
            f"Error: Apple's container is installed ({executable}) but its services are not "
            f"running{shown}. {spec.start_hint}"
        )
    return ProbeResult(rootless=False)


DOCKER_SPEC = EngineSpec(
    name="docker",
    display="Docker",
    executables=("docker",),
    identity=("--version",),
    parse_identity=_docker_identity,
    probe=("info", "--format", "{{json .}}"),
    parse_probe=_parse_docker_info,
    start_hint=(
        "Start Docker Desktop or OrbStack (macOS/Windows) or the docker service "
        "(`sudo systemctl start docker`), and check `docker context ls` / DOCKER_HOST, "
        "then retry."
    ),
    user_mapping_rootful="user",
    # Rootless docker maps container root to the invoking user already.
    user_mapping_rootless="none",
    selinux_flag=("--security-opt", "label=disable"),
)
PODMAN_SPEC = EngineSpec(
    name="podman",
    display="Podman",
    executables=("podman",),
    probe=("info", "--format", "{{.Host.Security.Rootless}}"),
    parse_probe=_parse_podman_rootless,
    start_hint=(
        "Start it with `podman machine start` (macOS/Windows) or check "
        "`podman info`, then retry."
    ),
    user_mapping_rootful="user",
    user_mapping_rootless="keep-id",
    selinux_flag=("--security-opt", "label=disable"),
)
APPLE_SPEC = EngineSpec(
    name="container",
    display="Apple container",
    executables=("container",),
    host_systems=frozenset({"darwin"}),
    host_machines=frozenset({"arm64"}),
    min_macos=APPLE_MIN_MACOS,
    identity=("--version",),
    parse_identity=_apple_identity,
    probe=("system", "status", "--format", "json"),
    parse_probe=_parse_apple_status,
    start_hint="Start them with `container system start`, then retry.",
    run_extra=("--progress", "none"),
    never_pull="presence",
    pull_step=("image", "pull", "--progress", "none", "--platform", "{platform}", "{image}"),
    user_mapping_rootful="user",
    user_mapping_rootless="user",
    selinux_flag=(),
    # Apple container 1.8.0 mounts only directories with --mount ("is not a
    # directory"), and its `-v FILE:...` shares the file's parent directory:
    # with the project mounted at /work and `-v PROJECT/f.tar:/t.tar:ro`,
    # /work is empty in the container. A staged private directory avoids both.
    file_mount="staged-dir",
    named_volumes=False,
    failure_codes=frozenset(APPLE_ENGINE_FAILURE_CODES),
)
ENGINE_SPECS: dict[str, EngineSpec] = {
    spec.name: spec for spec in (DOCKER_SPEC, PODMAN_SPEC, APPLE_SPEC)
}


@dataclass(frozen=True)
class ContainerEngine:
    name: str  # "docker", "podman", or "container" (Apple)
    executable: str
    rootless: bool
    image_store: str | None = None

    @property
    def spec(self) -> EngineSpec:
        return ENGINE_SPECS[self.name]


def _engine_name(executable: str) -> str | None:
    name = PureWindowsPath(executable).name if "\\" in executable else Path(executable).name
    name = name.lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return name if name in ENGINES else None


def _run_probe(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=PROBE_TIMEOUT_SECONDS,
        check=False,
    )


WINDOWS_CONTAINER_MESSAGE = (
    "Error: on Windows `container` is Microsoft's WSL container CLI, which texMini does "
    "not support. Use Docker Desktop or Podman, or run texMini inside WSL2."
)


def host_supports(spec: EngineSpec, host: HostInfo) -> str | None:
    """None if ``spec`` may run on ``host``, else why not."""
    if spec.host_systems is not None and host.system not in spec.host_systems:
        if spec is APPLE_SPEC and host.system == "windows":
            return WINDOWS_CONTAINER_MESSAGE
        return (
            f"Error: {spec.display} runs only on macOS {spec.min_macos} or later on Apple "
            "silicon; use docker or podman here."
        )
    if spec.host_machines is not None and host.machine not in spec.host_machines:
        return (
            f"Error: {spec.display} needs Apple silicon (this Mac is {host.machine}); "
            "use docker or podman."
        )
    if spec.min_macos is not None:
        version = host.macos_version
        if version is None or version[0] < spec.min_macos:
            shown = ".".join(map(str, version)) if version else "unknown"
            return (
                f"Error: {spec.display} needs macOS {spec.min_macos} or later (this Mac runs "
                f"{shown}); use docker or podman."
            )
    return None


def detect_container_engine(
    environ: Mapping[str, str] | None = None,
    which=None,
    run=None,
    host: HostInfo | None = None,
) -> ContainerEngine:
    """Select an engine, gate it on the host, check its identity, and probe it.

    Order: ``TEXMINI_CONTAINER_ENGINE`` (a name or path), then docker, then
    podman, then (macOS only) Apple's ``container``. The first one found on
    PATH is used.
    """
    import shutil

    environ = os.environ if environ is None else environ
    which = shutil.which if which is None else which
    run = _run_probe if run is None else run
    host = current_host() if host is None else host

    override = environ.get(ENGINE_ENV, "").strip()
    if override:
        name = _engine_name(override)
        if name is None:
            raise ContainerError(
                f"Error: {ENGINE_ENV}={override!r} must be docker, podman, container "
                "(Apple's, macOS only), or a path to one of them."
            )
        refusal = host_supports(ENGINE_SPECS[name], host)
        if refusal is not None:
            raise ContainerError(refusal)
        executable = which(override)
        if executable is None:
            raise ContainerError(
                f"Error: {ENGINE_ENV}={override!r} was not found on PATH. Install {name} "
                f"or unset {ENGINE_ENV}."
            )
        candidates = [(name, executable)]
    else:
        names = [name for name in ENGINES if host_supports(ENGINE_SPECS[name], host) is None]
        candidates = [(name, which(name)) for name in names]
        candidates = [(name, path) for name, path in candidates if path is not None]
        if not candidates:
            apple = " (or Apple's `container` on macOS 26+)" if host.system == "darwin" else ""
            raise ContainerError(
                f"Error: --container needs Docker or Podman{apple}, and neither was found on "
                "PATH. Install one (https://docs.docker.com/get-docker/ or https://podman.io), "
                "or drop --container to build natively."
            )
    name, executable = candidates[0]
    spec = ENGINE_SPECS[name]

    if spec.identity is not None and spec.parse_identity is not None:
        try:
            version = run([executable, *spec.identity])
        except (OSError, subprocess.SubprocessError):
            version = None
        name = spec.parse_identity(version, executable)
        spec = ENGINE_SPECS[name]

    try:
        result = run([executable, *spec.probe])
    except FileNotFoundError as error:
        raise ContainerError(
            f"Error: {name} ({executable}) could not be executed: {error}. "
            "Reinstall it or drop --container to build natively."
        ) from error
    except subprocess.TimeoutExpired as error:
        raise _not_running(spec, executable, f"no answer within {PROBE_TIMEOUT_SECONDS}s") from error
    except (OSError, subprocess.SubprocessError) as error:
        raise _not_running(spec, executable, str(error)) from error
    probe = spec.parse_probe(result, spec, executable)
    return ContainerEngine(
        name=name, executable=executable, rootless=probe.rootless, image_store=probe.image_store
    )


# ---------------------------------------------------------------------------
# Planning


@dataclass(frozen=True)
class Mount:
    source: str
    target: PurePosixPath
    kind: str = "bind"  # "bind" or "volume"
    read_only: bool = False
    file: bool = False  # a single file (bundle tarball), not a directory


@dataclass(frozen=True)
class ContainerPlan:
    image: str
    platform: str
    workdir: PurePosixPath
    mounts: tuple[Mount, ...]
    env: tuple[tuple[str, str], ...]
    texmini_args: tuple[str, ...]
    network: bool = True
    pull: bool = True


def project_mount_root(tex_file: Path, run_git=None) -> Path:
    """The git toplevel containing the document, else the document's directory."""
    directory = tex_file.resolve().parent
    run_git = _git_toplevel if run_git is None else run_git
    toplevel = run_git(directory)
    if toplevel is not None:
        root = Path(toplevel).resolve()
        if directory == root or root in directory.parents:
            return root
    return directory


def _git_toplevel(directory: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", os.fspath(directory), "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def container_path(host_path: Path, mount_root: Path) -> PurePosixPath:
    resolved = host_path.resolve()
    try:
        relative = resolved.relative_to(mount_root)
    except ValueError as error:
        raise TexMiniError(
            f"Error: {host_path} is outside the project mounted into the container "
            f"({mount_root}); only files under it are visible at {CONTAINER_WORKDIR}. "
            "Use a path inside the project."
        ) from error
    return CONTAINER_WORKDIR.joinpath(*relative.parts)


_CONSUMED_WITH_VALUE = ("--container-image", "--container-platform")
# Options whose value (after "=") is a host path: texMini's --receipt and the
# latexmk directory/file options. Matched after stripping leading dashes.
PATH_VALUE_OPTIONS = frozenset(
    {"receipt", "outdir", "output-directory", "auxdir", "aux-directory", "out2dir", "deps-out"}
)
# Options whose *next* argument is a host path (latexmk -r RCFILE) or is not a
# path at all and must never be rewritten (latexmk -e CODE, banner options).
_NEXT_IS_PATH = frozenset({"-r"})
_NEXT_IS_OPAQUE = frozenset({"-e", "-bm", "-bi", "-bs"})
_PATH_SUFFIXES = (".tex", ".bib")


def host_path_flavour() -> type[PurePath]:
    return PureWindowsPath if os.name == "nt" else PurePosixPath


def relative_to_posix(value: str, flavour: type[PurePath]) -> str:
    """A relative host path in POSIX form for the Linux side; others unchanged.

    Only Windows paths change (``chapters\\a.tex`` -> ``chapters/a.tex``);
    absolute or drive-qualified values and POSIX hosts are left alone.
    """
    if flavour is not PureWindowsPath or "\\" not in value:
        return value
    path = PureWindowsPath(value)
    if path.drive or path.root:
        return value
    return path.as_posix()


def forward_texmini_args(
    argv: Sequence[str],
    mount_root: Path,
    cwd: Path,
    bundle_target: PurePosixPath | None,
    flavour: type[PurePath] | None = None,
) -> list[str]:
    """Translate host arguments for the texMini inside the container.

    ``--container*`` options are consumed; ``--bundle`` points at its mount;
    absolute host paths (also in ``-opt=/path`` form) become ``/work`` paths.
    Relative paths are kept (the container's working directory mirrors
    ``cwd``); on Windows, relative paths in the document/.bib positionals and
    in path-taking options are converted to forward slashes.
    """
    flavour = host_path_flavour() if flavour is None else flavour
    forwarded: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--container":
            index += 1
            continue
        if arg in _CONSUMED_WITH_VALUE:
            index += 2
            continue
        if any(arg.startswith(f"{option}=") for option in _CONSUMED_WITH_VALUE):
            index += 1
            continue
        if arg == "--bundle" or arg.startswith("--bundle="):
            index += 2 if arg == "--bundle" else 1
            if bundle_target is not None:
                forwarded.extend(["--bundle", str(bundle_target)])
            continue
        if arg in _NEXT_IS_OPAQUE or arg in _NEXT_IS_PATH:
            forwarded.append(arg)
            if index + 1 < len(argv):
                value = argv[index + 1]
                if arg in _NEXT_IS_PATH:
                    value = _translate_path_value(value, mount_root, flavour)
                forwarded.append(value)
            index += 2
            continue
        forwarded.append(_translate_argument(arg, mount_root, cwd, flavour))
        index += 1
    return forwarded


def _translate_path_value(value: str, mount_root: Path, flavour: type[PurePath]) -> str:
    if Path(value).is_absolute():
        return str(container_path(Path(value), mount_root))
    return relative_to_posix(value, flavour)


def _translate_argument(
    arg: str, mount_root: Path, cwd: Path, flavour: type[PurePath] = PurePosixPath
) -> str:
    if not arg.startswith("-"):
        if Path(arg).is_absolute():
            return str(container_path(Path(arg), mount_root))
        if arg.lower().endswith(_PATH_SUFFIXES):
            return relative_to_posix(arg, flavour)
        return arg
    match = _OPTION_VALUE.fullmatch(arg)
    if match and Path(match.group(2)).is_absolute():
        return match.group(1) + str(container_path(Path(match.group(2)), mount_root))
    if match and match.group(1).lstrip("-").rstrip("=") in PATH_VALUE_OPTIONS:
        return match.group(1) + relative_to_posix(match.group(2), flavour)
    return arg


def unc_mount_root_error(root: str, flavour: type[PurePath]) -> str | None:
    """Why a Windows mount root cannot be bind-mounted, or None.

    Network shares (``\\\\server\\share``), WSL paths (``\\\\wsl$``,
    ``\\\\wsl.localhost``), and their ``\\\\?\\UNC\\`` forms are refused up
    front: Docker Desktop and Podman cannot share them into a Linux container.
    """
    if flavour is not PureWindowsPath:
        return None
    drive = PureWindowsPath(root).drive
    if drive.startswith(("\\\\?\\", "\\\\.\\")):
        is_unc = drive[4:].upper().startswith("UNC")
    else:
        is_unc = drive.startswith("\\\\")
    if not is_unc:
        return None
    return (
        f"Error: --container cannot mount {root}: it is a network or WSL path (UNC), which "
        "container engines cannot share into a Linux container. Run texMini inside WSL2 "
        "for a project that lives in WSL, or move the project to a local drive (for "
        "example C:\\Users\\you\\paper)."
    )


def _state_mount(value: str) -> Mount | None:
    value = value.strip()
    if not value or value.lower() == "ephemeral":
        return None
    if Path(value).is_absolute():
        path = Path(value)
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise TexMiniError(
                f"Error: {STATE_ENV}={value} could not be created ({error.strerror or error})."
            ) from error
        return Mount(os.fspath(path.resolve()), CONTAINER_STATE_DIR)
    if _VOLUME_NAME.fullmatch(value) is None:
        raise TexMiniError(
            f"Error: {STATE_ENV} must be 'ephemeral', a container volume name, or an "
            f"absolute host directory (got {value!r})."
        )
    return Mount(value, CONTAINER_STATE_DIR, kind="volume")


def plan_container_run(
    argv: Sequence[str],
    *,
    tex_file: str,
    image: ImageRef,
    platform: str,
    reproducible: bool,
    offline: bool,
    bundle: str | None,
    implied_flags: Sequence[str] = (),
    cwd: Path | None = None,
    environ: Mapping[str, str] | None = None,
    source_date_epoch=None,
    run_git=None,
    flavour: type[PurePath] | None = None,
) -> ContainerPlan:
    environ = os.environ if environ is None else environ
    flavour = host_path_flavour() if flavour is None else flavour
    cwd = (cwd or Path.cwd()).resolve()
    source = Path(tex_file)
    if not source.is_absolute():
        source = cwd / source
    mount_root = project_mount_root(source, run_git)
    refusal = unc_mount_root_error(os.fspath(mount_root), flavour)
    if refusal is not None:
        raise TexMiniError(refusal)
    try:
        cwd.relative_to(mount_root)
    except ValueError as error:
        raise TexMiniError(
            f"Error: --container mounts the project at {mount_root} (its git toplevel, or "
            f"the document's directory) as {CONTAINER_WORKDIR}, but the current directory "
            f"{cwd} is outside it. Run texMini from inside {mount_root}."
        ) from error
    workdir = container_path(cwd, mount_root)

    mounts = [Mount(os.fspath(mount_root), CONTAINER_WORKDIR)]
    state = _state_mount(environ.get(STATE_ENV, ""))
    if state is not None:
        mounts.append(state)

    bundle_target: PurePosixPath | None = None
    if bundle is not None:
        bundle_path = Path(bundle)
        if not bundle_path.is_absolute():
            bundle_path = cwd / bundle_path
        if not bundle_path.exists():
            raise TexMiniError(f"Error: Archival bundle not found: {bundle}")
        bundle_path = bundle_path.resolve()
        is_file = not bundle_path.is_dir()
        bundle_target = CONTAINER_BUNDLE_FILE if is_file else CONTAINER_BUNDLE_DIR
        mounts.append(Mount(os.fspath(bundle_path), bundle_target, read_only=True, file=is_file))
    elif offline and state is None:
        raise TexMiniError(
            "Error: --container --offline has nothing to build from: container state is "
            "ephemeral, so the locked packages are not available without the network. "
            "Pass --bundle PATH (made by `texmini bundle`), or set "
            f"{STATE_ENV} to a volume name or host directory that already holds them."
        )

    env: list[tuple[str, str]] = [(IN_CONTAINER_ENV, "1"), ("HOME", "/tmp")]
    if reproducible:
        if source_date_epoch is None:
            from .build import resolve_source_date_epoch as source_date_epoch
        epoch = source_date_epoch(source.resolve())
        if not valid_epoch(epoch):
            raise TexMiniError(
                "Error: SOURCE_DATE_EPOCH must be a non-negative integer Unix timestamp."
            )
        env.append(("SOURCE_DATE_EPOCH", epoch))
        env.append(("FORCE_SOURCE_DATE", "1"))
        env.append(("TZ", "UTC"))
    elif environ.get("SOURCE_DATE_EPOCH", "").strip():
        value = environ["SOURCE_DATE_EPOCH"].strip()
        if not valid_epoch(value):
            raise TexMiniError(
                "Error: SOURCE_DATE_EPOCH must be a non-negative integer Unix timestamp."
            )
        env.append(("SOURCE_DATE_EPOCH", value))
    if environ.get("TEXMINI_REPOSITORY", "").strip():
        env.append(("TEXMINI_REPOSITORY", environ["TEXMINI_REPOSITORY"].strip()))
    env.append((IMAGE_ENV, image.canonical))
    env.append((PLATFORM_ENV, platform))

    args = [*implied_flags, *forward_texmini_args(argv, mount_root, cwd, bundle_target, flavour)]
    isolated = bundle is not None or offline
    return ContainerPlan(
        image=image.canonical,
        platform=platform,
        workdir=workdir,
        mounts=tuple(mounts),
        env=tuple(env),
        texmini_args=tuple(args),
        network=not isolated,
        pull=not isolated,
    )


# ---------------------------------------------------------------------------
# Command construction


def _mount_args(mount: Mount, spec: EngineSpec = DOCKER_SPEC) -> list[str]:
    target = str(mount.target)
    if mount.kind == "volume":
        spec_text = f"type=volume,source={mount.source},target={target}"
        return ["--mount", spec_text + (",readonly" if mount.read_only else "")]
    source = mount.source
    if mount.file and spec.file_mount != "mount":
        # stage_file_mounts must have turned it into a directory mount.
        raise ContainerError(
            f"Error: {spec.display} cannot mount the single file {source}; it must be "
            "staged into a directory first."
        )
    if "," not in source and '"' not in source:
        spec_text = f"type=bind,source={source},target={target}"
        return ["--mount", spec_text + (",readonly" if mount.read_only else "")]
    # -v splits on ':'. It is the fallback for paths --mount cannot express
    # (',' separates --mount fields).
    _drive, rest = os.path.splitdrive(source)
    if ":" in rest:
        raise TexMiniError(
            f"Error: The path {source} contains both ',' and ':', which the container "
            "engine cannot mount. Move or rename the project directory."
        )
    return ["-v", f"{source}:{target}" + (":ro" if mount.read_only else "")]


class StagingArea:
    """Private temporary directories for files an engine mounts only as directories.

    Created lazily (``new_directory``) outside the project, under the system
    temporary directory unless ``parent`` is given, and removed by
    ``cleanup``. Use it as a context manager around both preparing and running
    the container, so the directories are removed after the run, also when it
    ends with Ctrl-C, SIGTERM or SIGHUP (``texmini._process.Terminated``).
    """

    def __init__(self, parent: str | os.PathLike[str] | None = None) -> None:
        self.parent = parent
        self.directories: list[Path] = []

    def new_directory(self) -> Path:
        import tempfile

        directory = Path(tempfile.mkdtemp(prefix="texmini-bundle-", dir=self.parent)).resolve()
        self.directories.append(directory)
        return directory

    def cleanup(self) -> None:
        import shutil

        while self.directories:
            shutil.rmtree(self.directories.pop(), ignore_errors=True)

    def __enter__(self) -> "StagingArea":
        return self

    def __exit__(self, *_exc_info) -> None:
        self.cleanup()


def _link_or_copy(source: str, target: Path) -> None:
    """Hard-link ``source`` to ``target``; copy it when linking is not possible."""
    import shutil

    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def stage_file_mounts(
    spec: EngineSpec, plan: ContainerPlan, staging: StagingArea | None
) -> ContainerPlan:
    """For ``file_mount == "staged-dir"``: mount a staged directory instead of a file.

    The only file mount is the bundle tarball. It is hard-linked (or copied
    across file systems) into a fresh private directory from ``staging``,
    that directory is mounted read-only at ``/texmini-bundle``, and the
    forwarded ``--bundle /texmini-bundle.tar`` becomes
    ``--bundle /texmini-bundle/NAME``. Other engines' plans are returned
    unchanged.
    """
    if spec.file_mount != "staged-dir" or not any(m.file for m in plan.mounts):
        return plan
    if staging is None:
        raise ValueError("a StagingArea is required to stage file mounts")
    mounts: list[Mount] = []
    args = list(plan.texmini_args)
    for mount in plan.mounts:
        if not mount.file:
            mounts.append(mount)
            continue
        if mount.target != CONTAINER_BUNDLE_FILE or any(
            m.target == CONTAINER_BUNDLE_DIR for m in plan.mounts
        ):
            raise ValueError(f"unexpected file mount at {mount.target}")
        directory = staging.new_directory()
        name = os.path.basename(mount.source)
        try:
            _link_or_copy(mount.source, directory / name)
        except OSError as error:
            raise TexMiniError(
                f"Error: Could not stage the bundle {mount.source} for {spec.display} in "
                f"{directory} ({error.strerror or error})."
            ) from error
        mounts.append(Mount(os.fspath(directory), CONTAINER_BUNDLE_DIR, read_only=True))
        staged = str(CONTAINER_BUNDLE_DIR / name)
        args = [
            staged if index > 0 and args[index - 1] == "--bundle" and arg == str(mount.target)
            else arg
            for index, arg in enumerate(args)
        ]
    return ContainerPlan(**{**plan.__dict__, "mounts": tuple(mounts), "texmini_args": tuple(args)})


def check_plan(spec: EngineSpec, plan: ContainerPlan) -> None:
    """Refuse a plan the engine cannot express, before anything is pulled or run."""
    for mount in plan.mounts:
        if mount.kind == "volume" and not spec.named_volumes:
            raise ContainerError(
                f"Error: {STATE_ENV}={mount.source} names a container volume, which "
                f"texMini does not use with {spec.display} (its volumes are root-owned "
                "disks the build user cannot write). Set it to an absolute host directory "
                f"instead, for example {STATE_ENV}=$HOME/.cache/texmini-container-state."
            )
        _mount_args(mount, spec)


def selinux_enforcing() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        return Path("/sys/fs/selinux/enforce").read_text().strip() == "1"
    except OSError:
        return False


def host_user_ids() -> tuple[int, int] | None:
    if not hasattr(os, "getuid"):
        return None  # Windows: the engine's VM maps file ownership itself
    return os.getuid(), os.getgid()


def build_container_argv(
    engine: ContainerEngine,
    plan: ContainerPlan,
    *,
    host_ids: tuple[int, int] | None,
    selinux: bool,
    spec: EngineSpec | None = None,
) -> list[str]:
    """The engine argv for ``plan``, driven only by the engine's ``EngineSpec``."""
    spec = engine.spec if spec is None else spec
    argv = [engine.executable, *spec.run_prefix, *spec.run_extra]
    if spec.platform_flag is not None:
        argv.extend([spec.platform_flag, plan.platform])
    if not plan.pull and spec.never_pull == "flag":
        argv.append("--pull=never")
    if not plan.network:
        argv.extend(["--network", "none"])
    if host_ids is not None:
        mapping = spec.user_mapping(engine.rootless)
        if mapping == "keep-id":
            argv.append("--userns=keep-id")
        elif mapping == "user":
            argv.extend(["--user", f"{host_ids[0]}:{host_ids[1]}"])
    if selinux:
        argv.extend(spec.selinux_flag)
    for mount in plan.mounts:
        argv.extend(_mount_args(mount, spec))
    argv.extend(["-w", str(plan.workdir)])
    for key, value in plan.env:
        argv.extend(["-e", f"{key}={value}"])
    argv.append(plan.image)
    argv.extend(plan.texmini_args)
    return argv


# ---------------------------------------------------------------------------
# Image preparation


def normalize_platform(value: str) -> str:
    """``linux/arm64/v8`` and ``linux/arm64`` are the same platform."""
    value = value.strip().lower()
    return value[: -len("/v8")] if value.endswith("/arm64/v8") else value


def _platform_of(os_name: object, architecture: object, variant: object = None) -> str:
    parts = [str(os_name or ""), str(architecture or "")]
    if variant:
        parts.append(str(variant))
    return normalize_platform("/".join(parts))


def pull_step_argv(engine: ContainerEngine, plan: ContainerPlan, spec: EngineSpec | None = None) -> list[str] | None:
    spec = engine.spec if spec is None else spec
    if spec.pull_step is None:
        return None
    return [
        engine.executable,
        *(part.format(platform=plan.platform, image=plan.image) for part in spec.pull_step),
    ]


def apple_image_list_argv(engine: ContainerEngine) -> list[str]:
    return [engine.executable, "image", "list", "--format", "json"]


def _reference_names(image: ImageRef) -> set[str]:
    """Names under which Apple's store may list ``image`` (docker.io is implied)."""
    suffix = f"@{image.digest}" if image.digest else (f":{image.tag}" if image.tag else ":latest")
    names = {image.name}
    first = image.name.split("/", 1)[0]
    if not ("." in first or ":" in first or first == "localhost") or "/" not in image.name:
        path = image.name if "/" in image.name else f"library/{image.name}"
        names.add(f"docker.io/{path}")
    return {name + suffix for name in names}


def apple_image_present(listing: str, image: ImageRef, platform: str) -> bool:
    """Whether Apple's local store holds ``image`` for exactly ``platform``.

    ``listing`` is ``container image list --format json``: one entry per
    reference, with an index digest (``configuration.descriptor.digest``)
    and one ``variants`` entry (``platform``, manifest ``digest``) per
    platform manifest stored locally. For a reference pinned to a single
    platform manifest, Apple 1.8.0 stores an index it synthesizes itself, so
    the pinned digest then matches the variant's digest, not the index's. ``container image inspect``
    would succeed with only another platform present, and ``--network none``
    does not stop the engine itself from pulling the missing one, so this
    checks the reference, the digest, and the platform variant together.
    Raises ContainerError when the listing cannot be read.
    """
    try:
        entries = json.loads(listing)
        if not isinstance(entries, list):
            raise ValueError("not a list")
        wanted_names = _reference_names(image)
        wanted_platform = normalize_platform(platform)
        for entry in entries:
            configuration = entry["configuration"]
            if configuration["name"] not in wanted_names:
                continue
            index_digest = configuration["descriptor"]["digest"]
            for variant in entry.get("variants") or []:
                found = variant["platform"]
                platform_matches = _platform_of(
                    found.get("os"), found.get("architecture"), found.get("variant")
                ) == wanted_platform
                # A pinned reference names either the index (multi-platform
                # image) or one platform manifest; Apple stores the latter
                # wrapped in an index of its own with a different digest.
                digest_matches = image.digest is None or image.digest in (
                    index_digest, variant["digest"]
                )
                if platform_matches and digest_matches:
                    return True
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise ContainerError(
            "Error: could not read Apple container's image list (`container image list "
            f"--format json`): {error}. Pull the image explicitly and retry."
        ) from error
    return False


def docker_inspect_platform_argv(engine: ContainerEngine, image: str) -> list[str]:
    return [
        engine.executable, "image", "inspect", "--format",
        "{{.Os}}/{{.Architecture}}{{if .Variant}}/{{.Variant}}{{end}}", image,
    ]


def _run_quiet(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, check=False,
    )


def _pull(engine: ContainerEngine, plan: ContainerPlan, run) -> None:
    argv = pull_step_argv(engine, plan)
    if argv is None:
        return
    result = run(argv)
    if result.returncode != 0:
        raise ContainerError(
            f"Error: {engine.spec.display} could not pull {plan.image} for {plan.platform}"
            f" ({_first_line(result.stderr) or f'exit {result.returncode}'})."
        )


def prepare_image(engine: ContainerEngine, plan: ContainerPlan, run=None) -> None:
    """Make sure the engine will run ``plan.image`` for ``plan.platform`` and nothing else.

    * Apple ``container``: require the exact platform variant of the
      reference to be local (``apple_image_present``), because Apple's ``run``
      would otherwise pull whatever is missing even with ``--network none``.
      If it is missing and the plan may pull, ``container image pull
      --platform P IMAGE`` (verified against the digest by the engine);
      ``--bundle``/``--offline`` runs refuse instead. Mutable tags are always
      pulled when pulling is allowed.
    * Docker with the classic image store, which keeps one platform per digest:
      refuse when the digest is present for another platform instead of letting
      the run fail or use it.
    * Otherwise nothing: ``--platform`` plus ``--pull=never`` express it.
    """
    run = _run_quiet if run is None else run
    spec = engine.spec
    image = parse_image_ref(plan.image)
    if spec.never_pull == "presence":
        # A mutable tag is always pulled. A digest-pinned image whose exact
        # platform variant is already local is not pulled again (the engine
        # verified it against the digest when it was pulled), like docker's
        # default --pull=missing; this also keeps images pulled from a plain-HTTP
        # registry (`--scheme http`) usable, since the pull step uses HTTPS.
        if plan.pull and image.digest is None:
            _pull(engine, plan, run)
            return
        result = run(apple_image_list_argv(engine))
        if result.returncode != 0:
            raise ContainerError(
                f"Error: could not list {spec.display} images "
                f"({_first_line(result.stderr) or f'exit {result.returncode}'})."
            )
        if apple_image_present(result.stdout or "", image, plan.platform):
            return
        if plan.pull:
            _pull(engine, plan, run)
            return
        raise ContainerError(
                f"Error: {plan.image} is not in {spec.display}'s local image store for "
                f"{plan.platform}, and --bundle/--offline container builds never pull. Pull it "
                f"while online: `{engine.executable} image pull --platform {plan.platform} "
                f"{plan.image}`, then retry."
            )
        return
    if engine.name == "docker" and engine.image_store == "classic":
        result = run(docker_inspect_platform_argv(engine, plan.image))
        if result.returncode != 0:
            return  # not present: docker pulls (or, with --pull=never, fails) itself
        present = normalize_platform((result.stdout or "").strip())
        if present and present != normalize_platform(plan.platform):
            raise ContainerError(
                f"Error: Docker's classic image store holds {plan.image} for {present}, and it "
                f"keeps only one platform per image digest, so it cannot run it for "
                f"{plan.platform}. texMini never substitutes another platform. Remove the local "
                f"copy (`docker image rm {plan.image}`) and pull the required one "
                f"(`docker pull --platform {plan.platform} {plan.image}`), or enable the "
                "containerd image store (Docker Desktop: Settings > General > Use containerd "
                "for pulling and storing images)."
            )


def prepare_container_command(
    engine: ContainerEngine,
    plan: ContainerPlan,
    *,
    host_ids: tuple[int, int] | None,
    selinux: bool,
    run=None,
    staging: StagingArea | None = None,
) -> list[str]:
    """stage_file_mounts, check_plan, prepare_image, then the engine argv.

    ``staging`` must outlive the run (see ``StagingArea``); it is needed only
    for engines that stage file mounts (Apple ``container`` with a bundle
    tarball).
    """
    plan = stage_file_mounts(engine.spec, plan, staging)
    check_plan(engine.spec, plan)
    prepare_image(engine, plan, run)
    return build_container_argv(engine, plan, host_ids=host_ids, selinux=selinux)


# ---------------------------------------------------------------------------
# Running


class _SignalForwarder:
    """Forwards SIGTERM/SIGHUP received by texMini to the engine CLI (POSIX).

    The engine CLI then stops its container; texMini waits for it and exits
    with 128 + the signal number. Without this, a lone SIGTERM killed texMini
    and orphaned a running container.
    """

    def __init__(self, process=None) -> None:
        self.process = process
        self.received: int | None = None

    def handle(self, signum, _frame=None) -> None:
        self.received = signum
        if self.process is not None:
            self._send(signum)

    def attach(self, process) -> None:
        """Forward to ``process`` from now on, and a signal that arrived before it."""
        self.process = process
        if self.received is not None:
            self._send(self.received)

    def _send(self, signum) -> None:
        try:
            self.process.send_signal(signum)
        except (ProcessLookupError, OSError):
            pass

    def install(self) -> dict[int, object]:
        import signal
        import threading

        from ._process import forwarded_signals

        if threading.current_thread() is not threading.main_thread():
            return {}
        previous = {}
        for signum in forwarded_signals():
            if signal.getsignal(signum) == signal.SIG_IGN:
                continue
            previous[signum] = signal.signal(signum, self.handle)
        return previous

    @staticmethod
    def restore(previous: Mapping[int, object]) -> None:
        import signal

        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _interrupt_engine(process, reporter, grace: tuple[float, float]) -> None:
    """Ctrl-C: SIGINT the engine CLI, then SIGTERM, then kill (POSIX)."""
    import signal

    steps = (
        (lambda: process.send_signal(signal.SIGINT), grace[0]),
        (lambda: process.send_signal(signal.SIGTERM), grace[1]),
    )
    for send, timeout in steps:
        try:
            send()
        except (ProcessLookupError, OSError):
            return
        try:
            process.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            continue
        except KeyboardInterrupt:
            continue  # a second Ctrl-C escalates at once
    try:
        process.kill()
    except (ProcessLookupError, OSError):
        pass
    process.wait()
    message = (
        "Warning: the engine did not stop; the container may still be running. "
        "Check with `docker ps` / `podman ps` / `container list` and stop it."
    )
    if reporter is not None and hasattr(reporter, "warning"):
        reporter.warning(message)
    else:
        print(message, file=sys.stderr)


def run_engine(
    argv: list[str],
    *,
    reporter=None,
    failure_codes=ENGINE_FAILURE_CODES,
    stdout=None,
    popen=None,
    grace: tuple[float, float] = INTERRUPT_GRACE_SECONDS,
    forward_signals: bool = True,
) -> int:
    """Run the engine CLI with inherited stdio (stdout optionally redirected).

    Shared by ``--container`` builds and ``texmini verify``. On POSIX,
    SIGTERM/SIGHUP are forwarded to the engine and re-raised as
    ``texmini._process.Terminated`` once it exits; Ctrl-C sends SIGINT to the
    engine, escalating to SIGTERM after ``grace[0]`` seconds and to a kill
    after ``grace[1]`` more, then re-raises ``KeyboardInterrupt``. Windows
    keeps the previous behaviour (wait up to 30 s, then terminate).
    Returns the exit status, with engine failures (``failure_codes``) reported
    through ``reporter`` and mapped to 1 when a reporter is given.
    """
    import signal

    from ._process import Terminated, deferred_signals

    popen = subprocess.Popen if popen is None else popen
    posix = os.name == "posix"
    # The forwarder is installed before the engine starts: a SIGTERM/SIGHUP
    # that arrives while Popen returns is recorded and forwarded by attach(),
    # instead of raising in this frame and orphaning the engine. Ctrl-C in
    # that window is held back the same way (deferred_signals).
    forwarder = _SignalForwarder()
    previous = forwarder.install() if (posix and forward_signals) else {}
    process = None
    try:
        try:
            with deferred_signals((signal.SIGINT,) if posix else ()):
                try:
                    process = popen(argv) if stdout is None else popen(argv, stdout=stdout)
                except OSError as error:
                    raise ContainerError(f"Error: Could not start {argv[0]}: {error}") from error
                forwarder.attach(process)
            returncode = process.wait()
        except KeyboardInterrupt:
            if process is None:
                raise
            if posix:
                _interrupt_engine(process, reporter, grace)
            else:
                try:
                    process.wait(timeout=30)
                except (KeyboardInterrupt, subprocess.TimeoutExpired):
                    process.terminate()
                    process.wait()
            raise
        except BaseException:
            # Anything else (an error, or Terminated when forwarding is off):
            # never leave the engine CLI running behind texMini.
            if process is not None and process.poll() is None:
                try:
                    process.kill()
                except (ProcessLookupError, OSError):
                    pass
                process.wait()
            raise
    finally:
        _SignalForwarder.restore(previous)
    if forwarder.received is not None:
        raise Terminated(forwarder.received)
    if returncode in failure_codes and reporter is not None:
        reporter.error(
            f"Error: The container engine could not run the image (exit {returncode}); "
            "see its message above. Check the image reference, platform, and mounts."
        )
        return 1
    return returncode


def engine_failure_codes(executable: str) -> frozenset[int]:
    """The failure codes of the engine whose CLI is ``executable``."""
    name = _engine_name(executable)
    return ENGINE_SPECS[name].failure_codes if name else frozenset(ENGINE_FAILURE_CODES)


def run_container(argv: list[str], reporter) -> int:
    """Run the engine for a ``--container`` build (see ``run_engine``)."""
    return run_engine(argv, reporter=reporter, failure_codes=engine_failure_codes(argv[0]))


def in_container(environ: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if environ is None else environ
    return environ.get(IN_CONTAINER_ENV) == "1"


def in_texmini_image(
    environ: Mapping[str, str] | None = None,
    *,
    system: str | None = None,
    marker: Path | None = None,
) -> bool:
    """Whether this process plausibly runs inside texMini's container image.

    Requires Linux, TEXMINI_IN_CONTAINER=1, and the root-owned marker file the
    Dockerfile bakes into the image. This guards against stamping a container
    claim by accident (an exported variable on a laptop); it is not proof. The
    proof is `texmini verify` rebuilding in the recorded image.
    """
    import platform as _platform

    system = _platform.system() if system is None else system
    marker = IMAGE_MARKER if marker is None else marker
    if system != "Linux" or not in_container(environ):
        return False
    try:
        status = marker.lstat()
    except OSError:
        return False
    import stat as _stat

    return _stat.S_ISREG(status.st_mode) and status.st_uid == 0 and not status.st_mode & 0o022


def valid_epoch(value: str) -> bool:
    return EPOCH_PATTERN.fullmatch(value) is not None


# ---------------------------------------------------------------------------
# In-image platform self-check

_MACHINE_PLATFORMS = {
    "x86_64": "linux/amd64",
    "amd64": "linux/amd64",
    "aarch64": "linux/arm64",
    "arm64": "linux/arm64",
}


def machine_platform(machine: str) -> str | None:
    """The container platform of a Linux ``uname -m`` value, or None if unknown."""
    return _MACHINE_PLATFORMS.get(machine.strip().lower())


def container_platform_mismatch(expected: str, machine: str) -> str | None:
    """None when ``machine`` runs ``expected``; else the refusal message."""
    actual = machine_platform(machine)
    if actual is not None and actual == normalize_platform(expected):
        return None
    shown = actual or f"an unknown machine type ({machine or 'empty'})"
    return (
        f"Error: The container runs {shown}, but {expected} was required. The engine did "
        "not honour the platform; nothing was built."
    )


def check_container_platform(
    environ: Mapping[str, str] | None = None,
    *,
    machine: str | None = None,
    in_image=None,
) -> None:
    """Inside texMini's image, refuse to build on a platform the host did not ask for.

    The host passes the required platform as TEXMINI_CONTAINER_PLATFORM. Raises
    ContainerError(kind=CONTAINER_PLATFORM); the CLI exits with
    EXIT_CONTAINER_PLATFORM.
    """
    import platform as _platform

    environ = os.environ if environ is None else environ
    expected = environ.get(PLATFORM_ENV, "").strip()
    if not expected:
        return
    if not (in_texmini_image(environ) if in_image is None else in_image):
        return
    machine = _platform.machine() if machine is None else machine
    message = container_platform_mismatch(expected, machine)
    if message is not None:
        raise ContainerError(message, FailureKind.CONTAINER_PLATFORM)


def platform_refusal_message(platform: str) -> str:
    """What the host knows when the container exits with EXIT_CONTAINER_PLATFORM.

    A 0.7.2 texMini in the image exits 78 only from the platform self-check,
    but the host cannot tell that apart from an older image (whose latexmk
    status passes through) or anything else that exits 78, so this states
    the status and its usual meaning, not a verdict.
    """
    return (
        f"Build failed: the container exited with status {EXIT_CONTAINER_PLATFORM}, the "
        "status texMini's in-image platform check uses when the container does not run "
        f"{platform}; see the message above."
    )


def run_texmini_in_container(config, argv: Sequence[str], tex_file: str, reporter) -> int:
    from .lockfile import load_lockfile, lockfile_path

    if in_container():
        raise ContainerError(
            "Error: texMini is already running inside its container "
            f"({IN_CONTAINER_ENV}=1); drop --container."
        )
    if config.watch:
        raise TexMiniError("Error: --container cannot be combined with --watch.")
    path = lockfile_path(tex_file)
    lock = load_lockfile(path) if config.locked or path.is_file() else None
    image, platform, warnings = resolve_container_image(
        config.container_image,
        config.container_platform,
        lock,
        locked=config.locked,
        lock_mode=config.lock,
    )
    for warning in warnings:
        reporter.warning(warning)
    implied: list[str] = []
    if config.engine is not None and not any(
        arg == "--engine" or arg.startswith("--engine=") for arg in argv
    ):
        implied.extend(["--engine", config.engine])
    if config.reproducible and not any(arg in {"--reproducible", "--hermetic"} for arg in argv):
        implied.append("--reproducible")
    if config.clean and "--clean" not in argv:
        implied.append("--clean")
    if not config.auto_install and "--no-install" not in argv:
        implied.append("--no-install")
    plan = plan_container_run(
        argv,
        tex_file=tex_file,
        image=image,
        platform=platform,
        reproducible=config.reproducible,
        offline=config.offline,
        bundle=config.bundle,
        implied_flags=implied,
    )
    engine = detect_container_engine()
    with StagingArea() as staging:
        command = prepare_container_command(
            engine, plan, host_ids=host_user_ids(), selinux=selinux_enforcing(),
            staging=staging,
        )
        reporter.status(
            f"Running texMini in {engine.name} container {plan.image} ({plan.platform})..."
        )
        if reporter.verbose:
            reporter.status(" ".join(command))
        returncode = run_container(command, reporter)
    if returncode == EXIT_CONTAINER_PLATFORM:
        reporter.error(platform_refusal_message(plan.platform))
    return returncode


__all__ = [
    "APPLE_SPEC",
    "DOCKER_SPEC",
    "ENGINE_SPECS",
    "EXIT_CONTAINER_PLATFORM",
    "PODMAN_SPEC",
    "SUPPORTED_CONTAINER_PLATFORMS",
    "ContainerEngine",
    "ContainerError",
    "ContainerPlan",
    "EngineSpec",
    "HostInfo",
    "ImageRef",
    "Mount",
    "StagingArea",
    "build_container_argv",
    "check_container_platform",
    "check_plan",
    "detect_container_engine",
    "parse_image_ref",
    "plan_container_run",
    "prepare_container_command",
    "prepare_image",
    "require_supported_platform",
    "resolve_container_image",
    "run_engine",
    "stage_file_mounts",
]
