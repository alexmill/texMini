"""Project lockfile (`texmini.lock`) parsing, generation, and validation."""

from __future__ import annotations

import json
import os
import re
import tempfile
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
        "packages": [
            {"name": pkg.name, "revision": pkg.revision} for pkg in sorted_packages
        ],
    }
    return json.dumps(payload, indent=2) + "\n"


def write_lockfile(path: Path, lock: ProjectLock) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = serialize_lockfile(lock)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=".texmini-lock-",
            dir=path.parent,
            delete=False,
        ) as handle:
            temporary_name = handle.name
            handle.write(serialized)
        os.replace(temporary_name, path)
    except BaseException:
        if temporary_name is not None:
            Path(temporary_name).unlink(missing_ok=True)
        raise
    return path


def _fls_managed_relative_paths(root: Path, layout: BuildLayout) -> set[str]:
    fls_path = layout.aux_dir / f"{layout.jobname}.fls"
    if not fls_path.is_file():
        return set()
    managed_root = root.resolve()
    base_dir = layout.source.parent.resolve()
    relative_paths: set[str] = set()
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
    return relative_paths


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

    filtered = sorted(
        name
        for name in package_names
        if name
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

    if manifest.snapshot_id != lock.snapshot_id:
        raise TexMiniError(
            f"Error: texmini.lock requires snapshot '{lock.snapshot_id}' "
            f"(created with texMini {lock.texmini_version}), but this texMini "
            f"provides snapshot '{manifest.snapshot_id}'. "
            f"Run with `uvx texmini=={lock.texmini_version} --locked ...` or "
            "regenerate the lockfile with `texmini --lock`."
        )
