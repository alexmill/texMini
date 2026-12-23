"""Project lockfile (`texmini.lock`) parsing, generation, and validation."""

from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path
from typing import Iterable

from texmini import __version__

from ._download import _validate_download_url
from .model import (
    ENGINE_ARGS,
    BuildLayout,
    LockedPackage,
    ProjectLock,
    SourceRequirements,
    TexMiniError,
)
from .reporting import Reporter
from .runtime import (
    ALLOWED_TLPDB_PATHS,
    DEFAULT_TLPDB_PATH,
    DIRECT_TOOL_PACKAGES,
    SHA256_PATTERN,
    SNAPSHOT_ID_PATTERN,
    TINYTEX_ENGINE_PACKAGES,
    RuntimeManifest,
    _portable_package_name,
    effective_repository,
    installed_tinytex_packages,
    parse_local_tlpdb,
    read_runtime_metadata,
    resolve_snapshot_manifest,
)

LOCKFILE_NAME = "texmini.lock"
LOCKFILE_SCHEMA_VERSION = 1
PACKAGE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")


def lockfile_path(tex_file: str | Path) -> Path:
    return Path(tex_file).resolve().parent / LOCKFILE_NAME


def parse_lockfile(data: object, source_label: str = LOCKFILE_NAME) -> ProjectLock:
    def invalid(detail: str) -> TexMiniError:
        return TexMiniError(f"Error: Invalid lockfile '{source_label}': {detail}.")

    if not isinstance(data, dict):
        raise invalid("expected a JSON object")
    if data.get("schema_version") != LOCKFILE_SCHEMA_VERSION:
        raise invalid("unsupported schema_version")

    texmini_version = data.get("texmini_version")
    if not isinstance(texmini_version, str) or not texmini_version.strip():
        raise invalid("texmini_version must be a non-empty string")

    snapshot_id = data.get("snapshot_id")
    if (
        not isinstance(snapshot_id, str)
        or SNAPSHOT_ID_PATTERN.fullmatch(snapshot_id) is None
        or ".." in snapshot_id
    ):
        raise invalid("snapshot_id must be a safe identifier")

    repository = data.get("repository")
    if not isinstance(repository, str) or not repository.strip():
        raise invalid("repository must be a valid URL")
    _validate_download_url(repository)

    tlpdb_sha256 = data.get("tlpdb_sha256")
    if tlpdb_sha256 is not None and (
        not isinstance(tlpdb_sha256, str)
        or SHA256_PATTERN.fullmatch(tlpdb_sha256) is None
    ):
        raise invalid("tlpdb_sha256 must be null or 64 lowercase hexadecimal digits")

    tlpdb_path = data.get("tlpdb_path", DEFAULT_TLPDB_PATH)
    if not isinstance(tlpdb_path, str) or tlpdb_path not in ALLOWED_TLPDB_PATHS:
        raise invalid(
            "tlpdb_path must be tlpkg/texlive.tlpdb.xz or tlpkg/texlive.tlpdb"
        )

    engine = data.get("engine")
    if not isinstance(engine, str) or engine not in ENGINE_ARGS:
        raise invalid("engine must be pdflatex, lualatex, or xelatex")

    shell_escape = data.get("shell_escape")
    if not isinstance(shell_escape, bool):
        raise invalid("shell_escape must be a boolean")

    raw_packages = data.get("packages")
    if not isinstance(raw_packages, list):
        raise invalid("packages must be a list")

    by_name: dict[str, LockedPackage] = {}
    for entry in raw_packages:
        if not isinstance(entry, dict):
            raise invalid("each package entry must be an object")
        name = entry.get("name")
        if not isinstance(name, str) or PACKAGE_NAME_PATTERN.fullmatch(name) is None:
            raise invalid(f"invalid package name: {name!r}")
        revision = entry.get("revision")
        if revision is not None and (
            isinstance(revision, bool) or not isinstance(revision, int) or revision < 0
        ):
            raise invalid(f"invalid revision for package {name!r}")
        if name in by_name:
            raise invalid(f"duplicate package entry: {name!r}")
        by_name[name] = LockedPackage(name=name, revision=revision)

    container_image = data.get("container_image")
    container_platform = data.get("container_platform")
    if container_image is not None:
        from .container import parse_image_ref, parse_platform

        if not isinstance(container_image, str):
            raise invalid("container_image must be a string")
        try:
            ref = parse_image_ref(container_image)
            if container_platform is not None:
                parse_platform(container_platform)
        except TexMiniError as error:
            raise invalid(str(error).removeprefix("Error: ").rstrip(".")) from error
        if not ref.pinned:
            raise invalid("container_image must be pinned by @sha256 digest")
        container_image = ref.canonical
    elif container_platform is not None:
        raise invalid("container_platform requires container_image")

    ordered_packages = tuple(by_name[name] for name in sorted(by_name))
    return ProjectLock(
        schema_version=LOCKFILE_SCHEMA_VERSION,
        texmini_version=texmini_version,
        snapshot_id=snapshot_id,
        repository=repository.rstrip("/"),
        tlpdb_sha256=tlpdb_sha256,
        tlpdb_path=tlpdb_path,
        engine=engine,
        shell_escape=shell_escape,
        packages=ordered_packages,
        container_image=container_image,
        container_platform=container_platform,
    )


def load_lockfile(path: Path) -> ProjectLock:
    if not path.is_file():
        raise TexMiniError(
            f"Error: Lockfile '{path.name}' not found beside the document ({path}). "
            "Run 'texmini --lock <document.tex>' to create it."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise TexMiniError(
            f"Error: Could not read lockfile '{path}': {error}"
        ) from error
    return parse_lockfile(data, source_label=str(path))


def serialize_lockfile(lock: ProjectLock) -> str:
    sorted_packages = sorted(lock.packages, key=lambda pkg: pkg.name)
    payload = {
        "schema_version": lock.schema_version,
        "texmini_version": lock.texmini_version,
        "snapshot_id": lock.snapshot_id,
        "repository": lock.repository,
        "tlpdb_sha256": lock.tlpdb_sha256,
        "tlpdb_path": lock.tlpdb_path,
        "engine": lock.engine,
        "shell_escape": lock.shell_escape,
    }
    # Optional fields are written only when set, so locks without a container
    # pin serialize exactly as before.
    if lock.container_image is not None:
        payload["container_image"] = lock.container_image
        payload["container_platform"] = lock.container_platform or "linux/amd64"
    payload["packages"] = [
        {"name": pkg.name, "revision": pkg.revision} for pkg in sorted_packages
    ]
    return json.dumps(payload, indent=2) + "\n"


def container_lock_fields(path: Path) -> tuple[str | None, str | None]:
    """Container pin to record when ``--lock`` writes ``path``.

    Inside a texMini container launched by ``--container`` the host forwards the
    pinned image; it is honoured only there (``TEXMINI_IN_CONTAINER=1``). Otherwise
    an existing lock's pin is carried forward, so a native re-lock never drops it.
    """
    from .container import (
        DEFAULT_CONTAINER_PLATFORM,
        IMAGE_ENV,
        PLATFORM_ENV,
        in_texmini_image,
        parse_image_ref,
        parse_platform,
    )

    image = os.environ.get(IMAGE_ENV, "").strip()
    if in_texmini_image() and image:
        ref = parse_image_ref(image)
        if not ref.pinned:
            raise TexMiniError(
                f"Error: texmini.lock records only digest-pinned container images, not {image!r}."
            )
        platform = os.environ.get(PLATFORM_ENV, "").strip() or DEFAULT_CONTAINER_PLATFORM
        return ref.canonical, parse_platform(platform)
    if not path.is_file():
        return None, None
    try:
        existing = load_lockfile(path)
    except TexMiniError:
        return None, None
    return existing.container_image, existing.container_platform


def check_container_lock(lock: ProjectLock) -> None:
    """Inside a ``--container`` run, the forwarded image must be the locked one."""
    from .container import IMAGE_ENV, in_container, parse_image_ref

    image = os.environ.get(IMAGE_ENV, "").strip()
    if not (in_container() and image and lock.container_image):
        return
    if parse_image_ref(image).canonical != lock.container_image:
        raise TexMiniError(
            f"Error: This container runs {image}, but texmini.lock pins "
            f"{lock.container_image}."
        )


def write_lockfile(path: Path, lock: ProjectLock) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = serialize_lockfile(lock)
    temporary_name: str | None = None
    try:
        # Create with 0o666 so the umask applies as for any ordinary file write
        # (NamedTemporaryFile would leave the lock 0600, unreadable to other uids).
        while temporary_name is None:
            candidate = path.parent / f".texmini-lock-{secrets.token_hex(6)}"
            try:
                descriptor = os.open(
                    candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666
                )
            except FileExistsError:
                continue
            temporary_name = os.fspath(candidate)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        os.replace(temporary_name, path)
    except BaseException:
        if temporary_name is not None:
            Path(temporary_name).unlink(missing_ok=True)
        raise
    return path


_FDB_INPUT = re.compile(r'"([^"\n]+)"\s+\S+\s+\S+\s+\S+\s+"[^"\n]*"')


def _fdb_recorded_inputs(layout: BuildLayout) -> list[str]:
    """Return rule inputs recorded by latexmk, including bibtex/makeindex inputs.

    The TeX recorder (.fls) does not see files read by bibliography or index
    tools; latexmk's own database records them as rule inputs.
    """
    database = layout.aux_dir / f"{layout.jobname}.fdb_latexmk"
    if not database.is_file():
        return []
    inputs: list[str] = []
    generated = False
    for line in database.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith('["'):
            generated = False
            continue
        if stripped.startswith("("):
            generated = stripped == "(generated)"
            continue
        if generated:
            continue
        match = _FDB_INPUT.fullmatch(stripped)
        if match:
            inputs.append(match.group(1))
    return inputs


def _managed_relative_path(path: Path, base_dir: Path, managed_root: Path) -> str | None:
    if not path.is_absolute():
        path = base_dir / path
    try:
        return path.resolve().relative_to(managed_root).as_posix()
    except (OSError, ValueError):
        return None


def _fls_managed_relative_paths(root: Path, layout: BuildLayout) -> set[str]:
    managed_root = root.resolve()
    relative_paths: set[str] = set()
    source_dir = layout.source.parent.resolve()
    for raw in _fdb_recorded_inputs(layout):
        relative = _managed_relative_path(Path(raw), source_dir, managed_root)
        if relative is not None:
            relative_paths.add(relative)
    fls_path = layout.aux_dir / f"{layout.jobname}.fls"
    if not fls_path.is_file():
        return relative_paths
    base_dir = source_dir
    for line in fls_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("PWD "):
            candidate_pwd = Path(line[4:].strip())
            if candidate_pwd.is_absolute():
                base_dir = candidate_pwd.resolve()
            continue
        if not line.startswith("INPUT "):
            continue
        raw = line[6:].strip()
        if not raw:
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = base_dir / path
        try:
            resolved = path.resolve()
            rel = resolved.relative_to(managed_root).as_posix()
        except (OSError, ValueError):
            continue
        relative_paths.add(rel)
    xdv_path = layout.aux_dir / f"{layout.jobname}.xdv"
    if xdv_path.is_file():
        from .fonts import xdv_native_font_paths

        for raw in xdv_native_font_paths(xdv_path):
            relative = _managed_relative_path(Path(raw), base_dir, managed_root)
            if relative is not None:
                relative_paths.add(relative)
    return relative_paths


def _architecture_only_packages(root: Path) -> set[str]:
    """Portable names of packages that exist only as platform binaries.

    TeX Live ships a few packages solely as ``<name>.<arch>`` (for example
    ``tlperl.windows`` and ``tlgs.windows``). Their portable name has no
    platform-independent package, so recording it would make texmini.lock
    unsatisfiable on every other platform. They are platform runtime
    components (part of that platform's TinyTeX baseline), not document
    dependencies, and are never locked.
    """
    tlpdb_path = root / "tlpkg" / "texlive.tlpdb"
    if not tlpdb_path.is_file():
        return set()
    names = set(
        re.findall(
            r"^name (\S+)$",
            tlpdb_path.read_text(encoding="utf-8", errors="replace"),
            re.MULTILINE,
        )
    )
    return {
        portable
        for name in names
        if (portable := _portable_package_name(name)) != name and portable not in names
    }


def collect_project_packages(
    root: Path,
    layout: BuildLayout,
    engine: str,
    requirements: SourceRequirements,
    attempted_packages: Iterable[str],
    env: dict[str, str] | None = None,
    reporter: Reporter | None = None,
) -> tuple[LockedPackage, ...]:
    revisions, file_to_package = parse_local_tlpdb(root)
    if not revisions:
        revisions = installed_tinytex_packages(root, env=env, reporter=reporter)

    package_names: set[str] = set()
    for rel_path in _fls_managed_relative_paths(root, layout):
        owner = file_to_package.get(rel_path)
        if owner:
            package_names.add(owner)

    for tool in requirements.tools:
        pkg = DIRECT_TOOL_PACKAGES.get(tool)
        if pkg:
            package_names.add(pkg)

    engine_pkg = TINYTEX_ENGINE_PACKAGES.get(engine)
    if engine_pkg:
        package_names.add(engine_pkg)

    for pkg in attempted_packages:
        if pkg:
            package_names.add(_portable_package_name(pkg))

    platform_only = _architecture_only_packages(root)
    filtered = sorted(
        name
        for name in package_names
        if name
        and name not in platform_only
        and not name.startswith(("00texlive", "scheme-", "collection-"))
        and PACKAGE_NAME_PATTERN.fullmatch(name) is not None
    )
    return tuple(
        LockedPackage(name=name, revision=revisions.get(name)) for name in filtered
    )


def build_project_lock(
    root: Path,
    layout: BuildLayout,
    manifest: RuntimeManifest,
    engine: str,
    shell_escape: bool,
    requirements: SourceRequirements,
    attempted_packages: Iterable[str],
    env: dict[str, str] | None = None,
    reporter: Reporter | None = None,
) -> ProjectLock:
    packages = collect_project_packages(
        root,
        layout,
        engine,
        requirements,
        attempted_packages,
        env=env,
        reporter=reporter,
    )
    return ProjectLock(
        schema_version=LOCKFILE_SCHEMA_VERSION,
        texmini_version=__version__,
        snapshot_id=manifest.snapshot_id,
        repository=effective_repository(manifest),
        tlpdb_sha256=manifest.tlpdb_sha256,
        tlpdb_path=manifest.tlpdb_path,
        engine=engine,
        shell_escape=shell_escape,
        packages=packages,
    )


def validate_runtime_for_lock(
    root: Path,
    lock: ProjectLock,
    manifest: RuntimeManifest,
) -> None:
    if root.exists():
        metadata = read_runtime_metadata(root)
        if metadata is None:
            raise TexMiniError(
                f"Error: Managed runtime at {root} has no {'.texmini-runtime.json'} "
                f"metadata and cannot be verified against texmini.lock "
                f"(expected snapshot '{lock.snapshot_id}')."
            )
        active_snapshot = metadata.get("snapshot_id")
        if not active_snapshot and isinstance(metadata.get("tinytex_version"), str):
            active_snapshot = f"tl-{metadata['tinytex_version']}"
        if active_snapshot != lock.snapshot_id:
            raise TexMiniError(
                f"Error: Active runtime snapshot '{active_snapshot}' does not match "
                f"texmini.lock snapshot '{lock.snapshot_id}'. "
                f"Use texMini {lock.texmini_version} or remove TEXMINI_TINYTEX_ROOT "
                "so texMini can select the locked snapshot runtime."
            )
        runtime_tlpdb_sha256 = metadata.get("tlpdb_sha256")
        if (
            lock.tlpdb_sha256 is not None
            and runtime_tlpdb_sha256 is not None
            and runtime_tlpdb_sha256 != lock.tlpdb_sha256
        ):
            raise TexMiniError(
                "Error: Active runtime TLPDB digest does not match texmini.lock "
                f"(runtime: {runtime_tlpdb_sha256}, lockfile: {lock.tlpdb_sha256}). "
                f"Delete {root} to recreate a clean runtime for snapshot "
                f"'{lock.snapshot_id}'."
            )
        return

    resolved = resolve_snapshot_manifest(lock.snapshot_id, manifest)
    if resolved is None:
        known = ", ".join(manifest.known_snapshots)
        raise TexMiniError(
            f"Error: texmini.lock requires snapshot '{lock.snapshot_id}' "
            f"(created with texMini {lock.texmini_version}), but this texMini "
            f"provides snapshot '{manifest.snapshot_id}' (known snapshots: {known}). "
            f"Run with `uvx texmini=={lock.texmini_version} --locked ...` or "
            "regenerate the lockfile with `texmini --lock`."
        )
