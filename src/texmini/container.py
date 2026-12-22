"""Opt-in container builds (``--container``) with digest-pinned Linux images.

The host side of ``texmini --container`` only plans and launches a container;
the build itself runs in the texMini inside the image. Planning is pure:
``plan_container_run`` turns the parsed CLI, the lockfile, and the host
environment into a ``ContainerPlan``, and ``build_container_argv`` turns a plan
and a detected engine into an argv list (no shell). Both are unit-tested for
docker and podman without a container engine installed.

The project is always mounted at ``/work`` so absolute in-container paths do
not depend on where the project lives on the host.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Mapping, Sequence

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
ENGINES = ("docker", "podman")
# Baked into texMini's image by the Dockerfile (root-owned, read-only). Together
# with Linux and TEXMINI_IN_CONTAINER=1 it is the evidence required before a
# build records a container image in texmini.lock or a receipt.
IMAGE_MARKER = Path("/etc/texmini/container-image")
EPOCH_PATTERN = re.compile(r"[0-9]{1,12}")
PROBE_TIMEOUT_SECONDS = 15
# Exit statuses the engine itself uses when it cannot create or start the container.
ENGINE_FAILURE_CODES = {125, 126, 127}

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

    ``kind`` is ``FailureKind.CONTAINER_UNAVAILABLE`` for engine problems and
    ``FailureKind.LOCK_DRIFT`` when the requested image contradicts the lock.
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
        return parse_image_ref(lock_image), effective_lock_platform, warnings

    ref = cli_ref or (parse_image_ref(lock_image) if lock_image is not None else None)
    if ref is None:
        raise ContainerError(
            "Error: --container needs a container image: pass --container-image "
            f"REGISTRY/IMAGE@sha256:<digest>, or record one in texmini.lock. {record_hint}"
        )
    if cli_ref is None:
        platform = platform or lock_platform
    platform = platform or DEFAULT_CONTAINER_PLATFORM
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
class ContainerEngine:
    name: str  # "docker" or "podman"
    executable: str
    rootless: bool


def _engine_name(executable: str) -> str | None:
    name = Path(executable).name.lower()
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


def _not_running(engine: str, executable: str, detail: str) -> ContainerError:
    if engine == "podman":
        hint = (
            "Start it with `podman machine start` (macOS/Windows) or check "
            "`podman info`, then retry."
        )
    else:
        hint = (
            "Start Docker Desktop or OrbStack (macOS/Windows) or the docker service "
            "(`sudo systemctl start docker`), and check `docker context ls` / DOCKER_HOST, "
            "then retry."
        )
    shown = f" ({detail})" if detail else ""
    return ContainerError(
        f"Error: {engine} is installed ({executable}) but its daemon is not responding{shown}. "
        f"{hint}"
    )


def detect_container_engine(
    environ: Mapping[str, str] | None = None,
    which=None,
    run=None,
) -> ContainerEngine:
    """Find docker or podman and confirm it can run containers.

    Order: ``TEXMINI_CONTAINER_ENGINE`` (a name or path), then docker, then podman.
    """
    import shutil

    environ = os.environ if environ is None else environ
    which = shutil.which if which is None else which
    run = _run_probe if run is None else run

    override = environ.get(ENGINE_ENV, "").strip()
    if override:
        name = _engine_name(override)
        if name is None:
            raise ContainerError(
                f"Error: {ENGINE_ENV}={override!r} must be docker, podman, or a path to one of them."
            )
        executable = which(override)
        if executable is None:
            raise ContainerError(
                f"Error: {ENGINE_ENV}={override!r} was not found on PATH. Install {name} "
                f"or unset {ENGINE_ENV}."
            )
        candidates = [(name, executable)]
    else:
        candidates = [(name, which(name)) for name in ENGINES]
        candidates = [(name, path) for name, path in candidates if path is not None]
        if not candidates:
            raise ContainerError(
                "Error: --container needs Docker or Podman, and neither was found on PATH. "
                "Install one (https://docs.docker.com/get-docker/ or https://podman.io), "
                "or drop --container to build natively."
            )
    name, executable = candidates[0]

    if name == "docker":
        # The podman-docker shim answers to `docker` but takes podman's flags.
        try:
            version = run([executable, "--version"])
        except (OSError, subprocess.SubprocessError):
            version = None
        if version is not None and (version.stdout or "").lower().startswith("podman"):
            name = "podman"

    if name == "podman":
        probe = [executable, "info", "--format", "{{.Host.Security.Rootless}}"]
    else:
        probe = [executable, "info", "--format", "{{json .SecurityOptions}}"]
    try:
        result = run(probe)
    except FileNotFoundError as error:
        raise ContainerError(
            f"Error: {name} ({executable}) could not be executed: {error}. "
            "Reinstall it or drop --container to build natively."
        ) from error
    except subprocess.TimeoutExpired as error:
        raise _not_running(name, executable, f"no answer within {PROBE_TIMEOUT_SECONDS}s") from error
    except (OSError, subprocess.SubprocessError) as error:
        raise _not_running(name, executable, str(error)) from error
    if result.returncode != 0:
        detail = next(
            (line.strip() for line in (result.stderr or "").splitlines() if line.strip()), ""
        )
        raise _not_running(name, executable, detail)
    output = (result.stdout or "").strip().lower()
    rootless = output == "true" if name == "podman" else "rootless" in output
    return ContainerEngine(name=name, executable=executable, rootless=rootless)


# ---------------------------------------------------------------------------
# Planning


@dataclass(frozen=True)
class Mount:
    source: str
    target: PurePosixPath
    kind: str = "bind"  # "bind" or "volume"
    read_only: bool = False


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


def forward_texmini_args(
    argv: Sequence[str],
    mount_root: Path,
    cwd: Path,
    bundle_target: PurePosixPath | None,
) -> list[str]:
    """Translate host arguments for the texMini inside the container.

    ``--container*`` options are consumed; ``--bundle`` points at its mount;
    absolute host paths (also in ``-opt=/path`` form) become ``/work`` paths.
    Relative paths are kept: the container's working directory mirrors ``cwd``.
    """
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
        forwarded.append(_translate_argument(arg, mount_root, cwd))
        index += 1
    return forwarded


def _translate_argument(arg: str, mount_root: Path, cwd: Path) -> str:
    if not arg.startswith("-") and Path(arg).is_absolute():
        return str(container_path(Path(arg), mount_root))
    match = _OPTION_VALUE.fullmatch(arg)
    if match and Path(match.group(2)).is_absolute():
        return match.group(1) + str(container_path(Path(match.group(2)), mount_root))
    return arg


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
) -> ContainerPlan:
    environ = os.environ if environ is None else environ
    cwd = (cwd or Path.cwd()).resolve()
    source = Path(tex_file)
    if not source.is_absolute():
        source = cwd / source
    mount_root = project_mount_root(source, run_git)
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
        bundle_target = CONTAINER_BUNDLE_DIR if bundle_path.is_dir() else CONTAINER_BUNDLE_FILE
        mounts.append(Mount(os.fspath(bundle_path), bundle_target, read_only=True))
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

    args = [*implied_flags, *forward_texmini_args(argv, mount_root, cwd, bundle_target)]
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


def _mount_args(mount: Mount) -> list[str]:
    target = str(mount.target)
    if mount.kind == "volume":
        spec = f"type=volume,source={mount.source},target={target}"
        return ["--mount", spec + (",readonly" if mount.read_only else "")]
    source = mount.source
    if "," not in source and '"' not in source:
        spec = f"type=bind,source={source},target={target}"
        return ["--mount", spec + (",readonly" if mount.read_only else "")]
    # --mount fields are comma separated; fall back to -v, which splits on ':'.
    _drive, rest = os.path.splitdrive(source)
    if ":" in rest:
        raise TexMiniError(
            f"Error: The path {source} contains both ',' and ':', which the container "
            "engine cannot mount. Move or rename the project directory."
        )
    return ["-v", f"{source}:{target}" + (":ro" if mount.read_only else "")]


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
) -> list[str]:
    argv = [engine.executable, "run", "--rm", "--init", "--platform", plan.platform]
    if not plan.pull:
        argv.append("--pull=never")
    if not plan.network:
        argv.extend(["--network", "none"])
    if host_ids is not None:
        if engine.name == "podman" and engine.rootless:
            argv.append("--userns=keep-id")
        elif not (engine.name == "docker" and engine.rootless):
            # Rootless docker maps container root to the invoking user already.
            argv.extend(["--user", f"{host_ids[0]}:{host_ids[1]}"])
    if selinux:
        argv.extend(["--security-opt", "label=disable"])
    for mount in plan.mounts:
        argv.extend(_mount_args(mount))
    argv.extend(["-w", str(plan.workdir)])
    for key, value in plan.env:
        argv.extend(["-e", f"{key}={value}"])
    argv.append(plan.image)
    argv.extend(plan.texmini_args)
    return argv


# ---------------------------------------------------------------------------
# Running


def run_container(argv: list[str], reporter) -> int:
    """Run the engine with inherited stdio and map its exit status."""
    import signal

    try:
        process = subprocess.Popen(argv)
    except OSError as error:
        raise ContainerError(f"Error: Could not start {argv[0]}: {error}") from error
    try:
        returncode = process.wait()
    except KeyboardInterrupt:
        # The engine CLI received the same interrupt and forwards it (--init
        # makes the container's PID 1 honour it); wait for it to clean up.
        try:
            returncode = process.wait(timeout=30)
        except (KeyboardInterrupt, subprocess.TimeoutExpired):
            process.send_signal(signal.SIGTERM)
            returncode = process.wait()
    if returncode in ENGINE_FAILURE_CODES:
        reporter.error(
            f"Error: The container engine could not run the image (exit {returncode}); "
            "see its message above. Check the image reference, platform, and mounts."
        )
        return 1
    return returncode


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
    command = build_container_argv(
        engine, plan, host_ids=host_user_ids(), selinux=selinux_enforcing()
    )
    reporter.status(f"Running texMini in {engine.name} container {plan.image} ({plan.platform})...")
    if reporter.verbose:
        reporter.status(" ".join(command))
    return run_container(command, reporter)


__all__ = [
    "ContainerEngine",
    "ContainerError",
    "ContainerPlan",
    "ImageRef",
    "Mount",
    "build_container_argv",
    "detect_container_engine",
    "parse_image_ref",
    "plan_container_run",
    "resolve_container_image",
]
