import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Iterable, Mapping

from texmini import __version__

from ._trace import span
from .model import DownloadError, IntegrityError, OfflineError, TexMiniError
from .project import analyze_source_requirements, project_source_files, strip_tex_comments
from .reporting import Reporter, run_command
from .recovery import (
    BUILD_TOOL_PACKAGES as DIRECT_TOOL_PACKAGES,
    ENGINE_PACKAGES as TINYTEX_ENGINE_PACKAGES,
    DependencyEvidence, authorize_recovery,
)

if TYPE_CHECKING:
    import tarfile


TINYTEX_RELEASE_BASE = "https://github.com/rstudio/tinytex-releases/releases/download"
RUNTIME_METADATA = ".texmini-runtime.json"
DEFAULT_TLPDB_PATH = "tlpkg/texlive.tlpdb.xz"
ALLOWED_TLPDB_PATHS = frozenset({"tlpkg/texlive.tlpdb.xz", "tlpkg/texlive.tlpdb"})
SNAPSHOT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
TLMGR_SEARCH_CHUNK_FILES = 32
TLMGR_SEARCH_PATTERN_CHARACTERS = 4000
LAYOUT_HOOK_TINYTEX_VERSIONS = frozenset({"2026.08"})
RUNTIME_ASSET_FORMATS = {
    "darwin": "tar.xz",
    "linux-x86_64": "tar.xz",
    "linux-arm64": "tar.xz",
    "linuxmusl-x86_64": "tar.xz",
    "windows-x86_64": "windows-sfx",
}
ALLOWED_ASSET_FORMATS = {
    "darwin": frozenset({"tar.xz"}),
    "linux-x86_64": frozenset({"tar.xz"}),
    "linux-arm64": frozenset({"tar.xz"}),
    "linuxmusl-x86_64": frozenset({"tar.xz"}),
    "windows-x86_64": frozenset({"windows-sfx", "tar.xz"}),
}
_TEXLIVE_ARCH_SUFFIXES = frozenset(
    {
        "aarch64-linux",
        "amd64-freebsd",
        "amd64-netbsd",
        "armhf-linux",
        "i386-freebsd",
        "i386-linux",
        "i386-netbsd",
        "i386-solaris",
        "universal-darwin",
        "win32",
        "windows",
        "x86_64-cygwin",
        "x86_64-darwin",
        "x86_64-darwinlegacy",
        "x86_64-linux",
        "x86_64-linuxmusl",
        "x86_64-solaris",
    }
)
_verified_tlpdbs: set[tuple[str, str, str]] = set()
_verified_tlpdb_files: dict[tuple[str, str, str], Path] = {}
_tlpdb_basename_indexes: dict[int, dict[str, list[tuple[str, str]]]] = {}


def clear_verified_tlpdb_cache() -> None:
    _verified_tlpdbs.clear()
    _verified_tlpdb_files.clear()
    _tlpdb_basename_indexes.clear()
    view_module = sys.modules.get("texmini.view")
    if view_module is not None and hasattr(view_module, "clear_snapshot_tlpdb_cache"):
        view_module.clear_snapshot_tlpdb_cache()


def download(
    url: str,
    destination: Path | str,
    expected_sha256: str | None = None,
    *,
    expected_sha512: str | None = None,
) -> None:
    from ._download import download as perform_download

    if expected_sha512 is None:
        perform_download(url, destination, expected_sha256)
    else:
        perform_download(
            url, destination, expected_sha256, expected_sha512=expected_sha512
        )


@dataclass(frozen=True)
class RuntimeAsset:
    filename: str
    sha256: str
    format: str


@dataclass(frozen=True)
class RuntimeManifest:
    schema_version: int
    tinytex_version: str
    repository: str
    assets: Mapping[str, RuntimeAsset]
    snapshot_id: str = ""
    tlpdb_sha256: str | None = None
    tlpdb_path: str = DEFAULT_TLPDB_PATH
    asset_base_url: str | None = None
    fallback_repositories: tuple[str, ...] = ()
    historical_snapshots: Mapping[str, "RuntimeManifest"] = MappingProxyType({})

    def __post_init__(self) -> None:
        if not self.snapshot_id:
            object.__setattr__(self, "snapshot_id", f"tl-{self.tinytex_version}")

    def snapshot(self, snapshot_id: str) -> "RuntimeManifest | None":
        if snapshot_id == self.snapshot_id:
            return self
        return self.historical_snapshots.get(snapshot_id)

    @property
    def known_snapshots(self) -> tuple[str, ...]:
        return (self.snapshot_id, *sorted(self.historical_snapshots))


def _validate_https_url(value: object, label: str, invalid) -> str:
    from urllib.parse import urlsplit

    if not isinstance(value, str):
        raise invalid(f"{label} must be an HTTPS URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise invalid(f"{label} must be an HTTPS URL without credentials")
    return value


def _expected_asset_filenames(tinytex_version: str, key: str, asset_format: str) -> tuple[str, ...]:
    if key == "windows-x86_64":
        if asset_format == "windows-sfx":
            return (f"TinyTeX-1-windows-v{tinytex_version}.exe",)
        if asset_format == "tar.xz":
            return (
                f"TinyTeX-1-windows-x86_64-v{tinytex_version}.tar.xz",
                f"TinyTeX-1-windows-v{tinytex_version}.tar.xz",
            )
        return ()
    return (f"TinyTeX-1-{key}-v{tinytex_version}.tar.xz",)


def _parse_snapshot_entry(
    data: object,
    *,
    schema_version: int,
    invalid,
    expected_snapshot_id: str | None = None,
) -> RuntimeManifest:
    if not isinstance(data, dict):
        raise invalid("snapshot entry must be an object")
    tinytex_version = data.get("tinytex_version")
    if not isinstance(tinytex_version, str) or re.fullmatch(
        r"[0-9]{4}\.[0-9]{2}", tinytex_version
    ) is None:
        raise invalid("tinytex_version must use YYYY.MM")
    repository = _validate_https_url(data.get("repository"), "repository", invalid)

    if schema_version >= 2:
        snapshot_id = data.get("snapshot_id", expected_snapshot_id)
        if (
            not isinstance(snapshot_id, str)
            or SNAPSHOT_ID_PATTERN.fullmatch(snapshot_id) is None
            or ".." in snapshot_id
        ):
            raise invalid("snapshot_id must be a safe identifier")
        if expected_snapshot_id is not None and snapshot_id != expected_snapshot_id:
            raise invalid(
                f"snapshot entry key '{expected_snapshot_id}' does not match snapshot_id '{snapshot_id}'"
            )
        tlpdb_sha256 = data.get("tlpdb_sha256")
        if tlpdb_sha256 is not None and (
            not isinstance(tlpdb_sha256, str)
            or SHA256_PATTERN.fullmatch(tlpdb_sha256) is None
        ):
            raise invalid(
                "tlpdb_sha256 must be null or 64 lowercase hexadecimal digits"
            )
        tlpdb_path = data.get("tlpdb_path", DEFAULT_TLPDB_PATH)
        if not isinstance(tlpdb_path, str) or tlpdb_path not in ALLOWED_TLPDB_PATHS:
            raise invalid(
                "tlpdb_path must be tlpkg/texlive.tlpdb.xz or tlpkg/texlive.tlpdb"
            )
        raw_asset_base = data.get("asset_base_url")
        asset_base_url = (
            None
            if raw_asset_base is None
            else _validate_https_url(raw_asset_base, "asset_base_url", invalid)
        )
        raw_fallbacks = data.get("fallback_repositories")
        if raw_fallbacks is None:
            parsed_fallbacks: tuple[str, ...] = ()
        elif isinstance(raw_fallbacks, list):
            parsed_fallbacks = tuple(
                _validate_https_url(item, "fallback_repositories", invalid).rstrip("/")
                for item in raw_fallbacks
            )
        else:
            raise invalid("fallback_repositories must be a list of HTTPS URLs")
    else:
        snapshot_id = f"tl-{tinytex_version}"
        tlpdb_sha256 = None
        tlpdb_path = DEFAULT_TLPDB_PATH
        asset_base_url = None
        parsed_fallbacks = ()

    raw_assets = data.get("assets")
    if not isinstance(raw_assets, dict) or set(raw_assets) != set(
        ALLOWED_ASSET_FORMATS
    ):
        raise invalid("asset keys do not exactly match supported platforms")

    assets: dict[str, RuntimeAsset] = {}
    for key, allowed_formats in ALLOWED_ASSET_FORMATS.items():
        raw_asset = raw_assets[key]
        if not isinstance(raw_asset, dict):
            raise invalid(f"{key} asset must be an object")
        if set(raw_asset) != {"filename", "sha256", "format"}:
            raise invalid(f"{key} asset fields are incomplete or unknown")
        filename = raw_asset["filename"]
        digest = raw_asset["sha256"]
        asset_format = raw_asset["format"]
        if asset_format not in allowed_formats:
            expected_list = " or ".join(sorted(allowed_formats))
            raise invalid(f"{key} format must be {expected_list}")
        if filename not in _expected_asset_filenames(tinytex_version, key, asset_format):
            raise invalid(f"{key} filename does not match the pinned version")
        if not isinstance(digest, str) or SHA256_PATTERN.fullmatch(digest) is None:
            raise invalid(f"{key} sha256 must be 64 lowercase hexadecimal digits")
        assets[key] = RuntimeAsset(filename, digest, asset_format)

    return RuntimeManifest(
        schema_version=schema_version,
        tinytex_version=tinytex_version,
        repository=repository,
        assets=MappingProxyType(assets),
        snapshot_id=snapshot_id,
        tlpdb_sha256=tlpdb_sha256,
        tlpdb_path=tlpdb_path,
        asset_base_url=asset_base_url,
        fallback_repositories=parsed_fallbacks,
    )


def _parse_runtime_manifest(data: object) -> RuntimeManifest:
    def invalid(detail: str) -> TexMiniError:
        return TexMiniError(f"Error: Invalid TinyTeX runtime manifest: {detail}.")

    if not isinstance(data, dict):
        raise invalid("unsupported schema")
    schema_version = data.get("schema_version")
    if schema_version not in {1, 2, 3}:
        raise invalid("unsupported schema")

    if schema_version == 3:
        default_id = data.get("default_snapshot")
        if (
            not isinstance(default_id, str)
            or SNAPSHOT_ID_PATTERN.fullmatch(default_id) is None
            or ".." in default_id
        ):
            raise invalid("default_snapshot must be a safe identifier")
        raw_snapshots = data.get("snapshots")
        if not isinstance(raw_snapshots, dict) or default_id not in raw_snapshots:
            raise invalid("snapshots must be an object containing default_snapshot")
        parsed_all = {
            sid: _parse_snapshot_entry(
                entry,
                schema_version=3,
                invalid=invalid,
                expected_snapshot_id=sid,
            )
            for sid, entry in raw_snapshots.items()
        }
        primary = parsed_all[default_id]
        historical = {sid: entry for sid, entry in parsed_all.items() if sid != default_id}
        return RuntimeManifest(
            schema_version=3,
            tinytex_version=primary.tinytex_version,
            repository=primary.repository,
            assets=primary.assets,
            snapshot_id=primary.snapshot_id,
            tlpdb_sha256=primary.tlpdb_sha256,
            tlpdb_path=primary.tlpdb_path,
            asset_base_url=primary.asset_base_url,
            fallback_repositories=primary.fallback_repositories,
            historical_snapshots=MappingProxyType(historical),
        )

    primary = _parse_snapshot_entry(data, schema_version=schema_version, invalid=invalid)
    raw_snapshots = data.get("snapshots")
    if raw_snapshots is None:
        return primary
    if schema_version < 2 or not isinstance(raw_snapshots, dict):
        raise invalid("snapshots must be an object")
    historical: dict[str, RuntimeManifest] = {}
    for sid, entry in raw_snapshots.items():
        if (
            not isinstance(sid, str)
            or SNAPSHOT_ID_PATTERN.fullmatch(sid) is None
            or ".." in sid
        ):
            raise invalid("snapshot key must be a safe identifier")
        parsed_entry = _parse_snapshot_entry(
            entry,
            schema_version=schema_version,
            invalid=invalid,
            expected_snapshot_id=sid,
        )
        if sid == primary.snapshot_id:
            if parsed_entry != primary:
                raise invalid(
                    f"snapshots[{sid!r}] disagrees with top-level default snapshot"
                )
            continue
        historical[sid] = parsed_entry
    return RuntimeManifest(
        schema_version=primary.schema_version,
        tinytex_version=primary.tinytex_version,
        repository=primary.repository,
        assets=primary.assets,
        snapshot_id=primary.snapshot_id,
        tlpdb_sha256=primary.tlpdb_sha256,
        tlpdb_path=primary.tlpdb_path,
        asset_base_url=primary.asset_base_url,
        fallback_repositories=primary.fallback_repositories,
        historical_snapshots=MappingProxyType(historical),
    )


def resolve_snapshot_manifest(
    snapshot_id: str | None, manifest: RuntimeManifest | None = None
) -> RuntimeManifest | None:
    """Return the manifest entry for ``snapshot_id`` (default or historical), or None."""
    base = manifest if manifest is not None else load_runtime_manifest()
    if snapshot_id is None:
        return base
    return base.snapshot(snapshot_id)


@lru_cache(maxsize=1)
def _load_runtime_manifest() -> RuntimeManifest:
    import json

    manifest_path = files("texmini").joinpath("runtime_manifest.json")
    try:
        with manifest_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise TexMiniError(
            f"Error: Could not read the TinyTeX runtime manifest: {error}"
        ) from error
    return _parse_runtime_manifest(data)


def load_runtime_manifest() -> RuntimeManifest:
    with span("manifest_load"):
        return _load_runtime_manifest()


def effective_repository(
    manifest: RuntimeManifest | None = None,
    override: str | None = None,
) -> str:
    from ._download import _validate_download_url

    env_repo = os.environ.get("TEXMINI_REPOSITORY", "").strip()
    if env_repo:
        repo = env_repo
    elif override:
        repo = override.strip()
    else:
        repo = (manifest or load_runtime_manifest()).repository
    _validate_download_url(repo)
    return repo.rstrip("/")


def fallback_repositories(
    manifest: RuntimeManifest | None = None,
) -> tuple[str, ...]:
    """Return validated fallback mirror URLs from env and manifest (in order)."""
    from ._download import _validate_download_url

    candidates: list[str] = []
    env_fallbacks = os.environ.get("TEXMINI_FALLBACK_REPOSITORIES", "").strip()
    if env_fallbacks:
        for raw in env_fallbacks.split(","):
            url = raw.strip()
            if not url:
                continue
            _validate_download_url(url)
            normalized = url.rstrip("/")
            if normalized not in candidates:
                candidates.append(normalized)
    resolved_manifest = manifest if manifest is not None else load_runtime_manifest()
    for url in resolved_manifest.fallback_repositories:
        normalized = url.rstrip("/")
        if normalized not in candidates:
            candidates.append(normalized)
    return tuple(candidates)


def download_from_mirrors(
    primary_repository: str,
    relative: str,
    destination: Path | str,
    *,
    expected_sha256: str | None = None,
    expected_sha512: str | None = None,
    fallbacks: tuple[str, ...] = (),
) -> str:
    """Download ``relative`` from ``primary_repository`` or verified fallback mirrors.

    Every candidate mirror is checked against the exact same pinned digest.
    Offline refusals fail immediately without trying fallbacks.
    """
    candidates: list[str] = []
    for repo in (primary_repository, *fallbacks):
        normalized = repo.rstrip("/")
        if normalized and normalized not in candidates:
            candidates.append(normalized)

    last_error: TexMiniError | None = None
    integrity_error: IntegrityError | None = None
    for repo in candidates:
        url = f"{repo}/{relative.lstrip('/')}"
        try:
            download(
                url,
                destination,
                expected_sha256=expected_sha256,
                expected_sha512=expected_sha512,
            )
            return repo
        except OfflineError:
            raise
        except IntegrityError as error:
            integrity_error = error
            last_error = error
        except DownloadError as error:
            last_error = error
    if integrity_error is not None:
        raise integrity_error
    assert last_error is not None
    raise last_error


def read_runtime_metadata(root: Path) -> dict[str, object] | None:
    import json

    metadata_path = root / RUNTIME_METADATA
    if not metadata_path.is_file():
        return None
    try:
        with metadata_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def runtime_supports_layout_hook(root: Path) -> bool:
    if os.environ.get("TEXMINI_DISABLE_LAYOUT_HOOK"):
        return False
    metadata = read_runtime_metadata(root)
    if metadata is None:
        return False
    try:
        sid = metadata.get("snapshot_id")
        manifest = resolve_snapshot_manifest(sid if isinstance(sid, str) else None)
        if manifest is None:
            return False
        platform_key = str(metadata["platform"])
        asset = manifest.assets[platform_key]
    except (KeyError, TypeError, ValueError):
        return False
    return (
        metadata.get("schema_version") in {1, 2}
        and metadata.get("tinytex_version") in LAYOUT_HOOK_TINYTEX_VERSIONS
        and metadata.get("tinytex_version") == manifest.tinytex_version
        and metadata.get("asset") == asset.filename
        and metadata.get("sha256") == asset.sha256
        and metadata.get("repository") == manifest.repository
    )


def tinytex_asset_urls(
    manifest: RuntimeManifest, asset: RuntimeAsset
) -> tuple[str, ...]:
    github_url = f"{TINYTEX_RELEASE_BASE}/v{manifest.tinytex_version}/{asset.filename}"
    if manifest.asset_base_url:
        mirrored_url = f"{manifest.asset_base_url.rstrip('/')}/{asset.filename}"
        if mirrored_url != github_url:
            return (mirrored_url, github_url)
    return (github_url,)


def tinytex_asset_url(manifest: RuntimeManifest, asset: RuntimeAsset) -> str:
    return tinytex_asset_urls(manifest, asset)[0]


COMMON_TEXLIVE_FILE_PACKAGES = {
    "8r.enc": "dvips",
    "amsmath.sty": "amsmath",
    "authoryear.bbx": "biblatex",
    "authoryear-comp.bbx": "biblatex",
    "authoryear-comp.cbx": "biblatex",
    "biblatex.sty": "biblatex",
    "csquotes.sty": "csquotes",
    "framed.sty": "framed",
    "geometry.sty": "geometry",
    "graphicx.sty": "graphics",
    "hyperref.sty": "hyperref",
    "imakeidx.sty": "imakeidx",
    "memoir.cls": "memoir",
    "minted.sty": "minted",
    "nomencl.sty": "nomencl",
    "numeric.cbx": "biblatex",
    "pgf.sty": "pgf",
    "plainnat.bst": "natbib",
    "tikz.sty": "pgf",
    "tocbasic.sty": "koma-script",
    "unsrtnat.bst": "natbib",
    "xcolor.sty": "xcolor",
}


def executable_on_path(command: str) -> str | None:
    return executable_on_path_with_env(command, os.environ)


def executable_on_path_with_env(command: str, env: dict[str, str]) -> str | None:
    path = env.get("PATH", os.defpath)
    for candidate in _platform_tool_names(command):
        if resolved := shutil.which(candidate, path=path):
            return resolved
    return None


def _platform_tool_names(command: str) -> tuple[str, ...]:
    if sys.platform != "win32" or Path(command).suffix:
        return (command,)
    return command, f"{command}.exe", f"{command}.bat"


def legacy_tinytex_root() -> Path:
    return Path.home() / ".texmini" / "TinyTeX"


def tinytex_root(snapshot_id: str | None = None) -> Path:
    configured = os.environ.get("TEXMINI_TINYTEX_ROOT")
    if configured:
        return Path(configured)
    sid = snapshot_id or load_runtime_manifest().snapshot_id
    return Path.home() / ".texmini" / "runtimes" / sid / "TinyTeX"


def package_map_path(snapshot_id: str | None = None) -> Path:
    configured = os.environ.get("TEXMINI_PACKAGE_MAP")
    if configured:
        return Path(configured)
    sid = snapshot_id or load_runtime_manifest().snapshot_id
    return Path.home() / ".texmini" / "runtimes" / sid / "package-map.json"


def display_path(path: Path) -> str:
    try:
        return os.fspath(Path("~") / path.relative_to(Path.home()))
    except ValueError:
        return os.fspath(path)


def tinytex_bin_dir(root: Path, executable: str = "latexmk") -> Path:
    if resolved := managed_executable(root, executable):
        return Path(resolved).parent
    raise TexMiniError(
        f"Error: TinyTeX does not provide {executable} at {root}. "
        f"Delete {root} and run texmini install-tinytex to recreate it."
    )


def managed_executable(root: Path, executable: str) -> str | None:
    bin_root = root / "bin"
    for path in sorted(bin_root.iterdir() if bin_root.exists() else []):
        for candidate in _platform_tool_names(executable):
            if resolved := shutil.which(candidate, path=os.fspath(path)):
                return resolved
    return None


def managed_tool(root: Path, executable: str) -> str:
    if resolved := managed_executable(root, executable):
        return resolved
    tinytex_bin_dir(root, executable)
    raise AssertionError("tinytex_bin_dir returned without resolving its tool")


def tinytex_env(root: Path, executable: str = "latexmk") -> dict[str, str]:
    env = os.environ.copy()
    bin_dir = tinytex_bin_dir(root, executable)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["LATEXMKRCSYS"] = os.fspath(Path(__file__).with_name("texmini_latexmkrc"))
    env.pop("TEXLIVE_DOWNLOADER", None)
    env["TL_DOWNLOAD_PROGRAM"] = os.path.abspath(sys.executable)
    env["TL_DOWNLOAD_ARGS"] = "-m texmini._download"
    return env


def tinytex_platform_key() -> str:
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform.startswith("linux"):
        machine = platform.machine().lower()
        libc = platform.libc_ver()[0].strip().lower()
        if not libc:
            # CPython's libc scan does not identify musl in Alpine's Python binary.
            try:
                probe = subprocess.run(
                    ["ldd", "--version"], stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True, check=False,
                )
            except OSError:
                probe = None
            if probe is not None and "musl" in probe.stdout.lower():
                libc = "musl"
        if libc not in {"glibc", "musl"}:
            raise _unsupported_platform(
                f"unrecognized Linux C library {libc or 'unknown'}"
            )
        if machine in {"aarch64", "arm64"}:
            if libc != "glibc":
                raise _unsupported_platform("Linux musl on ARM64")
            return "linux-arm64"
        if machine not in {"amd64", "x86_64"}:
            raise _unsupported_platform()
        return "linuxmusl-x86_64" if libc == "musl" else "linux-x86_64"
    if sys.platform == "win32":
        if platform.machine().lower() in {"amd64", "x86_64"}:
            return "windows-x86_64"
        raise _unsupported_platform()
    raise _unsupported_platform()


def _unsupported_platform(reason: str | None = None) -> TexMiniError:
    detail = f" ({reason})" if reason else ""
    return TexMiniError(
        f"Error: This platform is unsupported{detail}. Supported platforms are macOS "
        "(Apple Silicon and x86-64), Linux glibc (ARM64 and x86-64), Linux "
        "musl (x86-64), and Windows (x86-64)."
    )


def check_runtime_prerequisites(platform_key: str) -> None:
    if platform_key != "windows-x86_64" and executable_on_path("perl") is None:
        raise TexMiniError(
            "Error: Perl is required by TinyTeX on macOS and Linux.\n"
            "Install Perl with your operating system's package manager and retry."
        )


def validate_tinytex_archive_member(member: "tarfile.TarInfo") -> None:
    import posixpath

    path = member.name.replace("\\", "/")
    normalized_path = posixpath.normpath(path)

    def is_managed_path(candidate: str) -> bool:
        return any(
            candidate == root_name or candidate.startswith(f"{root_name}/")
            for root_name in ("TinyTeX", ".TinyTeX")
        )

    if "\0" in path or posixpath.isabs(path) or not is_managed_path(normalized_path):
        raise TexMiniError(f"Error: Unsafe path in TinyTeX archive: {member.name}")
    if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
        raise TexMiniError(
            f"Error: Unsupported entry in TinyTeX archive: {member.name}"
        )
    if member.issym() or member.islnk():
        link_path = member.linkname.replace("\\", "/")
        target = (
            posixpath.normpath(
                posixpath.join(posixpath.dirname(normalized_path), link_path)
            )
            if member.issym()
            else posixpath.normpath(link_path)
        )
        if posixpath.isabs(link_path) or not is_managed_path(target):
            raise TexMiniError(
                f"Error: Unsafe link in TinyTeX archive: {member.name} -> {member.linkname}"
            )


def _extract_tinytex_archive(archive_path: Path, destination: Path) -> Path:
    import tarfile

    with span("runtime_extract", format="tar.xz") as trace:
        with tarfile.open(archive_path, mode="r:xz") as archive:
            member_count = 0
            for member in archive:
                validate_tinytex_archive_member(member)
                if sys.version_info >= (3, 12):
                    archive.extract(member, destination, filter="fully_trusted")
                else:
                    archive.extract(member, destination)
                member_count += 1
            trace["member_count"] = member_count
        extracted_root = next(
            (
                candidate
                for root_name in ("TinyTeX", ".TinyTeX")
                if (candidate := destination / root_name).is_dir()
            ),
            None,
        )
        if extracted_root is None:
            raise TexMiniError(
                "Error: TinyTeX archive did not contain a TinyTeX runtime."
            )
        return extracted_root


def _extract_tinytex_windows_sfx(
    archive_path: Path, destination: Path, reporter: Reporter
) -> Path:
    result = run_command(
        [os.fspath(archive_path), "-y", f"-o{destination}"],
        reporter=reporter,
        cwd=destination.parent,
        check=False,
    )
    if result.returncode != 0:
        raise TexMiniError(
            f"Error: The TinyTeX Windows extractor exited with status {result.returncode}."
        )
    extracted_root = destination / "TinyTeX"
    if not extracted_root.is_dir():
        raise TexMiniError(
            "Error: The TinyTeX Windows extractor did not create a TinyTeX runtime."
        )
    return extracted_root


def validate_tinytex_runtime(root: Path, platform_key: str) -> None:
    with span("runtime_validation", platform=platform_key):
        required_tools = ("latexmk", "tlmgr", "kpsewhich", "pdflatex", "lualatex")
        for tool in required_tools:
            managed_tool(root, tool)
        if platform_key == "windows-x86_64":
            required_files = (
                root / "bin" / "windows" / "runscript.tlu",
                root / "tlpkg" / "tlperl" / "bin" / "perl.exe",
            )
            for path in required_files:
                if not path.is_file():
                    raise TexMiniError(
                        f"Error: TinyTeX does not provide {path.name} at {root}. "
                        f"Delete {root} and run texmini install-tinytex to recreate it."
                    )


def _write_runtime_metadata(
    root: Path,
    manifest: RuntimeManifest,
    platform_key: str,
    asset: RuntimeAsset,
    *,
    repository: str | None = None,
) -> None:
    import json

    metadata = {
        "schema_version": 2,
        "texmini_version": __version__,
        "snapshot_id": manifest.snapshot_id,
        "tinytex_version": manifest.tinytex_version,
        "platform": platform_key,
        "asset": asset.filename,
        "sha256": asset.sha256,
        "repository": repository or manifest.repository,
        "tlpdb_sha256": manifest.tlpdb_sha256,
    }
    with (root / RUNTIME_METADATA).open("w", encoding="utf-8") as handle:
        json.dump(metadata, handle, indent=2)
        handle.write("\n")


def _download_runtime_asset(
    manifest: RuntimeManifest,
    asset: RuntimeAsset,
    destination: Path,
    reporter: Reporter,
    source=None,
) -> None:
    """Fetch the pinned TinyTeX archive, verifying its SHA-256.

    With an archival bundle ``source`` the archive is copied from the bundle
    (and verified while copying); the network is never used.
    """
    if source is not None:
        source.fetch_runtime_asset(asset.filename, destination, sha256=asset.sha256)
        return
    urls = tinytex_asset_urls(manifest, asset)
    last_error: TexMiniError | None = None
    for index, url in enumerate(urls):
        try:
            download(url, destination, asset.sha256)
            return
        except TexMiniError as error:
            last_error = error
            if index + 1 < len(urls):
                reporter.status(
                    f"Mirror download failed for {asset.filename}; "
                    "falling back to upstream release..."
                )
                continue
            raise
    if last_error is not None:
        raise last_error


def _maybe_report_legacy_runtime(root: Path, reporter: Reporter) -> None:
    if os.environ.get("TEXMINI_TINYTEX_ROOT"):
        return
    legacy = legacy_tinytex_root()
    if not legacy.exists():
        return
    runtimes_dir = Path.home() / ".texmini" / "runtimes"
    try:
        resolved_root = root.resolve()
        if not resolved_root.is_relative_to(runtimes_dir.resolve()):
            return
        if legacy.resolve() == resolved_root:
            return
    except OSError:
        return
    reporter.status(
        f"Note: Found a legacy managed runtime at {display_path(legacy)}. "
        "texMini now stores runtimes per snapshot under "
        f"{display_path(root.parent)}; the legacy directory was left untouched."
    )


def install_tinytex_runtime(
    root: Path,
    reporter: Reporter | None = None,
    announce_existing: bool = False,
    *,
    source=None,
    manifest: RuntimeManifest | None = None,
) -> None:
    import tempfile

    reporter = reporter or Reporter()
    platform_key = tinytex_platform_key()
    with span("runtime_prerequisites", platform=platform_key):
        check_runtime_prerequisites(platform_key)
    if root.exists():
        validate_tinytex_runtime(root, platform_key)
        if announce_existing or reporter.verbose:
            reporter.status("Using the existing private TinyTeX runtime.")
        return

    _maybe_report_legacy_runtime(root, reporter)
    manifest = manifest if manifest is not None else load_runtime_manifest()
    try:
        asset = manifest.assets[platform_key]
    except KeyError as error:
        raise _unsupported_platform() from error
    root.parent.mkdir(parents=True, exist_ok=True)
    reporter.status(f"Preparing TinyTeX {manifest.tinytex_version} for {platform_key}.")
    reporter.status("Expect about 300–350 MB of disk use for the managed runtime.")
    reporter.status(
        f"Copying {asset.filename} from the archival bundle..."
        if source is not None
        else f"Downloading {asset.filename}..."
    )
    with tempfile.TemporaryDirectory(
        prefix=".texmini-install-", dir=root.parent
    ) as temporary_directory:
        staging_parent = Path(temporary_directory)
        archive_path = staging_parent / asset.filename
        payload = staging_parent / "payload"
        payload.mkdir()
        if source is not None:
            _download_runtime_asset(manifest, asset, archive_path, reporter, source=source)
        else:
            _download_runtime_asset(manifest, asset, archive_path, reporter)
        reporter.status(f"Verified {asset.filename}.")
        reporter.status("Installing the private TinyTeX runtime...")
        if asset.format == "tar.xz":
            extracted_root = _extract_tinytex_archive(archive_path, payload)
        elif asset.format == "windows-sfx":
            extracted_root = _extract_tinytex_windows_sfx(
                archive_path, payload, reporter
            )
        else:
            raise TexMiniError(
                f"Error: Unsupported TinyTeX asset format: {asset.format}"
            )
        validate_tinytex_runtime(extracted_root, platform_key)
        _write_runtime_metadata(extracted_root, manifest, platform_key, asset)
        # Record the pristine baseline before tlmgr can ever mutate the runtime;
        # locked builds compose their isolated TeX views from this record.
        from .view import BASELINE_DIR_NAME, capture_baseline

        with span("baseline_capture"):
            capture_baseline(
                extracted_root, extracted_root / BASELINE_DIR_NAME, platform_key
            )
        extracted_root.rename(root)


install_tinytex_archive = install_tinytex_runtime


def install_tinytex(verbose: bool = False) -> int:
    reporter = Reporter(verbose)
    try:
        install_tinytex_runtime(tinytex_root(), reporter, announce_existing=True)
        return 0
    except TexMiniError as error:
        reporter.error(str(error))
        return 1


def tex_source_requirements(tex_file: str) -> tuple[list[str], list[str]]:
    if not os.path.isfile(os.fspath(tex_file)):
        return [], []
    requirements = analyze_source_requirements(tex_file)
    packages = [DIRECT_TOOL_PACKAGES[tool] for tool in requirements.tools]
    return list(requirements.files), list(dict.fromkeys(packages))


def tex_source_package_files(tex_file: str) -> list[str]:
    source_files, _ = tex_source_requirements(tex_file)
    return source_files


def missing_tinytex_source_files(
    root: Path,
    tex_file: str,
    env: dict[str, str] | None = None,
    source_files: list[str] | None = None,
    source_paths: Iterable[Path] | None = None,
    reporter: Reporter | None = None,
    project_scan_complete: bool = False,
) -> list[str]:
    env = tinytex_env(root) if env is None else env
    source_files = (
        tex_source_package_files(tex_file) if source_files is None else source_files
    )
    if not source_files:
        return []

    source_directory = Path(tex_file).resolve().parent
    project_root = Path.cwd().resolve()
    try:
        source_directory.relative_to(project_root)
    except ValueError:
        project_root = source_directory
    source_paths = (
        project_source_files(tex_file) if source_paths is None else list(source_paths)
    )
    source_directories = {path.parent for path in source_paths}
    local_files = {
        file_name for file_name in source_files if is_project_source_reference(file_name)
    }
    for file_name in source_files:
        if file_name in local_files:
            continue
        normalized = file_name.replace("\\", "/").lstrip("/")
        matching_sources: list[Path] = []
        for path in source_paths:
            if path.name != normalized.rsplit("/", 1)[-1]:
                continue
            if "/" not in normalized:
                matching_sources.append(path)
                continue
            try:
                relative = path.resolve().relative_to(project_root).as_posix()
            except ValueError:
                continue
            if relative == normalized or relative.endswith(f"/{normalized}"):
                matching_sources.append(path)
        if matching_sources:
            local_files.add(file_name)
            continue
        if any((directory / file_name).is_file() for directory in source_directories):
            local_files.add(file_name)
    candidates = [file_name for file_name in source_files if file_name not in local_files]
    if candidates and not project_scan_complete:
        requested_by_basename: dict[str, list[tuple[str, str]]] = {}
        for file_name in candidates:
            normalized = file_name.replace("\\", "/").lstrip("/")
            requested_by_basename.setdefault(normalized.rsplit("/", 1)[-1], []).append(
                (file_name, normalized)
            )
        with span("local_file_discovery", required_file_count=len(candidates)) as trace:
            scanned_files = 0
            for directory, _, file_names in os.walk(project_root):
                root_directory = Path(directory)
                for name in file_names:
                    scanned_files += 1
                    requested = requested_by_basename.get(name)
                    if not requested:
                        continue
                    relative = (root_directory / name).relative_to(project_root).as_posix()
                    for file_name, normalized in requested:
                        if relative == normalized or relative.endswith(f"/{normalized}"):
                            local_files.add(file_name)
            trace["scanned_file_count"] = scanned_files
    search_files = [
        file_name for file_name in source_files if file_name not in local_files
    ]
    if not search_files:
        return []
    result = run_command(
        [managed_tool(root, "kpsewhich"), *search_files],
        reporter=reporter,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
        cwd=source_directory,
    )
    found_files = {
        os.path.basename(line) for line in result.stdout.splitlines() if line
    }
    return [file_name for file_name in search_files if file_name not in found_files]


def babel_resource_files(
    root: Path,
    tex_file: str,
    candidates: list[str],
    *,
    env: dict[str, str],
    reporter: Reporter,
) -> list[str]:
    loaders = {f"babel-{Path(name).stem.lower()}.tex": name for name in candidates}
    result = run_command(
        [managed_tool(root, "kpsewhich"), *loaders],
        env=env, reporter=reporter, cwd=Path(tex_file).resolve().parent,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False,
    )
    found = {Path(line).name: Path(line) for line in result.stdout.splitlines() if line}
    resources: list[str] = []
    for loader, candidate in loaders.items():
        path = found.get(loader)
        if path is None:
            resources.append(candidate)
            continue
        if not (
            path.resolve().is_relative_to(root.resolve())
            or Path(os.path.abspath(path)).is_relative_to(Path(os.path.abspath(root)))
        ):
            continue
        source = strip_tex_comments(path.read_text(encoding="utf-8", errors="replace"))
        # Babel's literal declaration is authoritative for aliases. Dynamic or
        # ambiguous declarations require TeX interpretation and remain untouched.
        names = re.findall(
            r"\\BabelDefinitionFile\s*\{[01]\}\s*\{([A-Za-z][A-Za-z0-9-]*)\}", source,
        )
        if len(names) == 1:
            resources.append(f"{names[0]}.ldf")
    return list(dict.fromkeys(resources))


def is_explicit_local_reference(file_name: str) -> bool:
    normalized = file_name.replace("\\", "/")
    return (
        normalized.startswith(("./", "../", "/"))
        or bool(re.match(r"^[A-Za-z]:/", normalized))
    )


def is_project_source_reference(file_name: str) -> bool:
    normalized = file_name.replace("\\", "/")
    return is_explicit_local_reference(file_name) or "/" in normalized


def load_package_map(path: Path) -> dict[str, str]:
    import json

    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    return {str(key): str(value) for key, value in data.items() if value}


def save_package_map(path: Path, package_map: dict[str, str]) -> None:
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(package_map, handle, indent=2, sort_keys=True)
        handle.write("\n")


def tlmgr_search_candidates(output: str) -> list[tuple[str, str]]:
    candidates: list[tuple[str, str]] = []
    pending_package: str | None = None
    for line in output.splitlines():
        if pending_package and line[:1].isspace() and "texmf-dist/" in line:
            candidates.append((pending_package, line.strip()))
            continue
        package_name, separator, rest = line.partition(":")
        if (
            not separator
            or not package_name
            or not all(char.isalnum() or char in "_.+-" for char in package_name)
        ):
            continue
        if "texmf-dist/" in rest:
            candidates.append((package_name, rest.strip()))
            pending_package = None
            continue
        if not rest.strip():
            pending_package = package_name
            continue
        pending_package = None
    return candidates


_NON_RUNTIME_TEXMF_PREFIXES = ("texmf-dist/doc/", "texmf-dist/source/")


def _is_runtime_texmf_path(path: str) -> bool:
    normalized = path.replace("\\", "/").lstrip("/")
    return not normalized.startswith(_NON_RUNTIME_TEXMF_PREFIXES)


def package_from_tlmgr_search(output: str) -> str | None:
    packages = {
        package
        for package, path in tlmgr_search_candidates(output)
        if _is_runtime_texmf_path(path)
    }
    return next(iter(packages)) if len(packages) == 1 else None


def _tlmgr_search_chunks(file_names: list[str]) -> list[list[str]]:
    chunks: list[list[str]] = []
    current: list[str] = []
    current_length = 0
    for file_name in file_names:
        escaped_length = len(re.escape(file_name.replace("\\", "/"))) + 1
        if current and (
            len(current) >= TLMGR_SEARCH_CHUNK_FILES
            or current_length + escaped_length > TLMGR_SEARCH_PATTERN_CHARACTERS
        ):
            chunks.append(current)
            current = []
            current_length = 0
        current.append(file_name)
        current_length += escaped_length
    if current:
        chunks.append(current)
    return chunks


def _tlmgr_search_pattern(file_names: list[str]) -> str:
    escaped = [re.escape(name.replace("\\", "/").lstrip("/")) for name in file_names]
    return f"/(?:{'|'.join(escaped)})$"


def _packages_for_searched_files(
    file_names: list[str], output: str
) -> dict[str, str]:
    candidates = tlmgr_search_candidates(output)
    resolved: dict[str, str] = {}
    for file_name in file_names:
        normalized = file_name.replace("\\", "/").lstrip("/")
        packages = {
            package
            for package, path in candidates
            if _is_runtime_texmf_path(path)
            and path.replace("\\", "/").endswith(f"/{normalized}")
        }
        if len(packages) == 1:
            resolved[file_name] = next(iter(packages))
    return resolved


def common_texlive_package_for_file(file_name: str) -> str | None:
    if file_name.endswith(".tfm"):
        stem = file_name[:-4]
        if (
            len(stem) > 4
            and stem[0] in {"e", "t"}
            and stem[1:4] == "crm"
            and stem[4:].isdigit()
        ):
            return "ec"
    return COMMON_TEXLIVE_FILE_PACKAGES.get(file_name)


def _tlmgr_command(root: Path) -> list[str]:
    if sys.platform == "win32":
        # Bypass cmd.exe so package-search regexes are passed as literal arguments.
        return [
            os.fspath(root / "tlpkg" / "tlperl" / "bin" / "perl.exe"),
            os.fspath(root / "texmf-dist" / "scripts" / "texlive" / "tlmgr.pl"),
        ]
    return [managed_tool(root, "tlmgr")]


def _persist_verified_tlpdb(
    source: Path, expected_sha256: str, tlpdb_path: str
) -> Path | None:
    try:
        from .view import runtime_state_dir

        state_dir = runtime_state_dir(tinytex_root())
        cache = state_dir / "tlpdb" / f"{expected_sha256}-{Path(tlpdb_path).name}"
        cache.parent.mkdir(parents=True, exist_ok=True)
        if not cache.is_file():
            staging = cache.with_name(f".{cache.name}.{os.getpid()}.tmp")
            shutil.copyfile(source, staging)
            os.replace(staging, cache)
        return cache
    except OSError:
        return None


def verify_repository_tlpdb(
    repository: str,
    expected_sha256: str | None,
    tlpdb_path: str = DEFAULT_TLPDB_PATH,
    reporter: Reporter | None = None,
) -> bool:
    import tempfile

    if expected_sha256 is None:
        return False
    if SHA256_PATTERN.fullmatch(expected_sha256) is None:
        raise TexMiniError(
            "Error: Expected repository tlpdb_sha256 must be 64 lowercase hexadecimal digits."
        )
    if tlpdb_path not in ALLOWED_TLPDB_PATHS:
        raise TexMiniError(f"Error: Unsupported repository tlpdb path: {tlpdb_path}")

    normalized_repo = repository.rstrip("/")
    cache_key = (normalized_repo, tlpdb_path, expected_sha256)
    if cache_key in _verified_tlpdbs:
        return True

    url = f"{normalized_repo}/{tlpdb_path}"
    with span("tlpdb_verify", tlpdb_path=tlpdb_path):
        with tempfile.TemporaryDirectory(prefix="texmini-tlpdb-") as temporary_directory:
            destination = Path(temporary_directory) / Path(tlpdb_path).name
            try:
                download_from_mirrors(
                    normalized_repo,
                    tlpdb_path,
                    destination,
                    expected_sha256=expected_sha256,
                    fallbacks=fallback_repositories(),
                )
            except IntegrityError as error:
                raise IntegrityError(
                    f"Error: Repository package database integrity check failed for {url} "
                    f"(expected SHA-256 {expected_sha256})."
                ) from error
            except TexMiniError as error:
                if "SHA-256 integrity check failed" in str(error):
                    raise IntegrityError(
                        f"Error: Repository package database integrity check failed for {url} "
                        f"(expected SHA-256 {expected_sha256})."
                    ) from error
                raise
            persisted = _persist_verified_tlpdb(destination, expected_sha256, tlpdb_path)
    _verified_tlpdbs.add(cache_key)
    if persisted is not None:
        _verified_tlpdb_files[cache_key] = persisted
    if reporter is not None and reporter.verbose:
        reporter.status(f"Verified pinned TeX Live database ({tlpdb_path}).")
    return True


def _tlpdb_basename_index(packages: Mapping[str, object]) -> dict[str, list[tuple[str, str]]]:
    key = id(packages)
    cached = _tlpdb_basename_indexes.get(key)
    if cached is not None:
        return cached
    index: dict[str, list[tuple[str, str]]] = {}
    for name, package in packages.items():
        if name.startswith("00texlive"):
            continue
        portable = _portable_package_name(name)
        for rel_path in package.files:
            normalized = rel_path.replace("\\", "/")
            if not _is_runtime_texmf_path(normalized):
                continue
            basename = normalized.rsplit("/", 1)[-1]
            index.setdefault(basename, []).append((portable, normalized))
    if len(_tlpdb_basename_indexes) >= 4:
        _tlpdb_basename_indexes.clear()
    _tlpdb_basename_indexes[key] = index
    return index


def _resolve_packages_from_snapshot_tlpdb(
    root: Path,
    file_names: list[str],
    repository: str,
    tlpdb_sha256: str,
    tlpdb_path: str,
    reporter: Reporter | None = None,
) -> dict[str, str] | None:
    from .view import load_snapshot_tlpdb, runtime_state_dir

    cache_key = (repository.rstrip("/"), tlpdb_path, tlpdb_sha256)
    candidate_state_dirs: list[Path] = [runtime_state_dir(root)]
    verified_file = _verified_tlpdb_files.get(cache_key)
    if verified_file is not None:
        candidate_state_dirs.append(verified_file.parent.parent)

    packages = None
    seen_dirs: set[Path] = set()
    for state_dir in candidate_state_dirs:
        resolved_dir = Path(os.path.abspath(state_dir))
        if resolved_dir in seen_dirs:
            continue
        seen_dirs.add(resolved_dir)
        packages = load_snapshot_tlpdb(
            state_dir,
            repository,
            tlpdb_sha256,
            tlpdb_path,
            reporter,
            allow_download=False,
        )
        if packages is not None:
            break
    if packages is None:
        return None

    index = _tlpdb_basename_index(packages)
    resolved: dict[str, str] = {}
    for file_name in file_names:
        normalized = file_name.replace("\\", "/").lstrip("/")
        basename = normalized.rsplit("/", 1)[-1]
        providers = {
            package
            for package, rel in index.get(basename, ())
            if rel.endswith(f"/{normalized}")
        }
        if len(providers) == 1:
            resolved[file_name] = next(iter(providers))
    return resolved


def _resolve_tlmgr_repository_context(
    repository: str | None = None,
    tlpdb_sha256: str | None = None,
    tlpdb_path: str | None = None,
    reporter: Reporter | None = None,
) -> tuple[str, list[str], dict[str, str]]:
    manifest = load_runtime_manifest()
    repo = effective_repository(manifest, repository)
    expected_sha256 = (
        manifest.tlpdb_sha256 if tlpdb_sha256 is None else tlpdb_sha256
    )
    db_path = manifest.tlpdb_path if tlpdb_path is None else tlpdb_path
    extra_args: list[str] = []
    extra_env: dict[str, str] = {}
    if expected_sha256 is not None:
        verify_repository_tlpdb(repo, expected_sha256, db_path, reporter=reporter)
        extra_args.append("--verify-repo=none")
        extra_env["TEXMINI_EXPECTED_TLPDB_SHA256"] = expected_sha256
        extra_env["TEXMINI_EXPECTED_TLPDB_PATH"] = db_path
    return repo, extra_args, extra_env


def resolve_tinytex_packages(
    root: Path,
    missing_files: list[str],
    cache_path: Path | None = None,
    env: dict[str, str] | None = None,
    reporter: Reporter | None = None,
    *,
    repository: str | None = None,
    tlpdb_sha256: str | None = None,
    tlpdb_path: str | None = None,
) -> dict[str, str]:
    env = tinytex_env(root, "tlmgr") if env is None else _tlmgr_env(env)
    cache_path = package_map_path() if cache_path is None else cache_path
    package_map = load_package_map(cache_path)
    resolved: dict[str, str] = {}
    updated = False
    uncached: list[str] = []

    for missing_file in dict.fromkeys(missing_files):
        if is_explicit_local_reference(missing_file):
            continue
        cached_package = package_map.get(missing_file)
        if cached_package:
            resolved[missing_file] = cached_package
            continue
        built_in_package = common_texlive_package_for_file(missing_file)
        if built_in_package:
            package_map[missing_file] = built_in_package
            resolved[missing_file] = built_in_package
            updated = True
            continue
        uncached.append(missing_file)

    if uncached:
        repo, repo_args, repo_env = _resolve_tlmgr_repository_context(
            repository, tlpdb_sha256, tlpdb_path, reporter=reporter
        )
        searched: dict[str, str] | None = None
        if "TEXMINI_EXPECTED_TLPDB_SHA256" in repo_env:
            searched = _resolve_packages_from_snapshot_tlpdb(
                root,
                uncached,
                repo,
                repo_env["TEXMINI_EXPECTED_TLPDB_SHA256"],
                repo_env["TEXMINI_EXPECTED_TLPDB_PATH"],
                reporter=reporter,
            )
        if searched is not None:
            for missing_file, package in searched.items():
                package_map[missing_file] = package
                resolved[missing_file] = package
                updated = True
        else:
            tlmgr_env = {**env, **repo_env}
            for chunk in _tlmgr_search_chunks(uncached):
                result = run_command(
                    [
                        *_tlmgr_command(root),
                        "--repository",
                        repo,
                        *repo_args,
                        "search",
                        "--global",
                        "--file",
                        _tlmgr_search_pattern(chunk),
                    ],
                    reporter=reporter,
                    env=tlmgr_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    check=False,
                )
                _report_tlmgr_failure(result, reporter)
                searched = _packages_for_searched_files(chunk, result.stdout)
                for missing_file, package in searched.items():
                    package_map[missing_file] = package
                    resolved[missing_file] = package
                    updated = True

    if updated:
        save_package_map(cache_path, package_map)
    return resolved


def install_tinytex_packages(
    root: Path,
    packages: list[str],
    env: dict[str, str] | None = None,
    reporter: Reporter | None = None,
    *,
    repository: str | None = None,
    tlpdb_sha256: str | None = None,
    tlpdb_path: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = tinytex_env(root, "tlmgr") if env is None else _tlmgr_env(env)
    repo, repo_args, repo_env = _resolve_tlmgr_repository_context(
        repository, tlpdb_sha256, tlpdb_path, reporter=reporter
    )
    tlmgr_env = {**env, **repo_env}
    # A frozen repository can be newer than its TinyTeX baseline. Keep the
    # baseline manager and install the entire batch without a self-update.
    if repo_env:
        repo_args.extend(["--machine-readable", "--force"])
    command = [
        managed_tool(root, "tlmgr"),
        "--repository",
        repo,
        *repo_args,
        "install",
        *packages,
    ]
    options = dict(
        reporter=reporter,
        env=tlmgr_env,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    result = run_command(command, **options)
    # Windows tlmgr can report this refusal while returning a successful status.
    if "tlmgr itself needs to be updated" in (result.stdout or "").lower():
        if reporter is not None:
            reporter.status("Updating the managed TeX Live package manager...")
        result = run_command(
            [
                managed_tool(root, "tlmgr"),
                "--repository",
                repo,
                *repo_args,
                "update",
                "--self",
            ],
            **options,
        )
        if result.returncode == 0:
            result = run_command(command, **options)
    _report_tlmgr_failure(result, reporter)
    return result


def _portable_package_name(name: str, arch: str | None = None) -> str:
    if arch and name.endswith(f".{arch}"):
        return name[: -(len(arch) + 1)]
    base, dot, suffix = name.rpartition(".")
    if dot and base and suffix in _TEXLIVE_ARCH_SUFFIXES:
        return base
    return name


def parse_local_tlpdb(root: Path) -> tuple[dict[str, int], dict[str, str]]:
    """Parse local tlpkg/texlive.tlpdb into (package_revisions, relpath_to_package)."""
    from .view import parse_tlpdb

    tlpdb_path = root / "tlpkg" / "texlive.tlpdb"
    if not tlpdb_path.is_file():
        return {}, {}

    revisions: dict[str, int] = {}
    file_to_package: dict[str, str] = {}
    packages = parse_tlpdb(tlpdb_path.read_text(encoding="utf-8", errors="replace"))
    for name, package in packages.items():
        if name.startswith("00texlive"):
            continue
        portable = _portable_package_name(name)
        if package.revision is not None:
            if portable == name or portable not in revisions:
                revisions[portable] = package.revision
        for rel_path in package.files:
            file_to_package[rel_path.replace("\\", "/")] = portable
    return revisions, file_to_package


def installed_tinytex_packages(
    root: Path,
    env: dict[str, str] | None = None,
    reporter: Reporter | None = None,
) -> dict[str, int]:
    revisions, _ = parse_local_tlpdb(root)
    if revisions or (root / "tlpkg" / "texlive.tlpdb").is_file():
        return revisions
    tlmgr_env = tinytex_env(root, "tlmgr") if env is None else _tlmgr_env(env)
    result = run_command(
        [
            *_tlmgr_command(root),
            "info",
            "--only-installed",
            "--data",
            "name,revision",
        ],
        reporter=reporter,
        env=tlmgr_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return {}
    installed: dict[str, int] = {}
    for line in (result.stdout or "").splitlines():
        name, sep, rev_text = line.partition(",")
        if not sep:
            continue
        name = name.strip()
        if not name or name.startswith("00texlive"):
            continue
        try:
            rev = int(rev_text.strip())
        except ValueError:
            continue
        portable = _portable_package_name(name)
        if portable == name or portable not in installed:
            installed[portable] = rev
    return installed


def _report_tlmgr_failure(
    result: subprocess.CompletedProcess[str], reporter: Reporter | None
) -> None:
    if result.returncode == 0 or reporter is None or reporter.verbose:
        return
    lines = [line for line in (result.stdout or "").splitlines() if line.strip()]
    if lines:
        reporter.error("TeX Live package manager output:")
        for line in lines[-5:]:
            reporter.error(line)


def _tlmgr_env(env: dict[str, str]) -> dict[str, str]:
    managed_env = env.copy()
    managed_env.pop("TEXLIVE_DOWNLOADER", None)
    managed_env["TL_DOWNLOAD_PROGRAM"] = os.path.abspath(sys.executable)
    managed_env["TL_DOWNLOAD_ARGS"] = "-m texmini._download"
    return managed_env


def ensure_tinytex_engine(
    root: Path,
    engine: str,
    env: dict[str, str],
    reporter: Reporter,
    *,
    repository: str | None = None,
    tlpdb_sha256: str | None = None,
    tlpdb_path: str | None = None,
) -> None:
    if managed_executable(root, engine):
        return
    package = TINYTEX_ENGINE_PACKAGES.get(engine)
    if package is None:
        raise TexMiniError(
            f"Error: TinyTeX does not provide {engine} at {root}. "
            f"Delete {root} and run texmini install-tinytex to recreate it."
        )
    plan = authorize_recovery([
        DependencyEvidence(engine, "tool", "selected engine", "lookup", "managed",
                           (package,), "supported-tool"),
    ], auto_install=True)
    if not plan.packages:
        raise TexMiniError(f"Error: Recovery was not authorized for {engine}.")
    reporter.status(f"Installing the {engine} engine...")
    extra_kwargs: dict[str, object] = {}
    if repository is not None:
        extra_kwargs["repository"] = repository
    if tlpdb_sha256 is not None:
        extra_kwargs["tlpdb_sha256"] = tlpdb_sha256
    if tlpdb_path is not None:
        extra_kwargs["tlpdb_path"] = tlpdb_path
    result = install_tinytex_packages(
        root, list(plan.packages), env, reporter, **extra_kwargs
    )
    if result.returncode != 0:
        raise TexMiniError(f"Error: TinyTeX could not install the {engine} engine.")
    if managed_executable(root, engine) is None:
        raise TexMiniError(
            f"Error: TinyTeX installed {package}, but did not provide {engine}."
        )
