"""Offline archival bundles of a locked TeX closure (`texmini bundle`).

A bundle holds exactly what a ``--locked`` build of one project needs beyond
texMini itself: the project's ``texmini.lock``, the snapshot's package
database (pinned by the lock's ``tlpdb_sha256``), the containers of the locked
packages that the TinyTeX baseline does not provide, and optionally the pinned
TinyTeX archives. Its layout mirrors the snapshot bucket::

    bundle.json
    texmini.lock
    tlnet/tlpkg/texlive.tlpdb.xz
    tlnet/archive/<package>.tar.xz
    tlnet/archive/<package>.<arch>.tar.xz
    tinytex/<pinned TinyTeX archive>          (--include-runtime)

Trust never comes from the bundle. The project's own ``texmini.lock`` pins
the database digest, the database pins every container's SHA-512, and the
packaged runtime manifest pins every TinyTeX archive's SHA-256. ``bundle.json``
is an index checked for consistency only. Every member is verified before
anything is extracted, installed, or compiled, and again while it is copied.
"""

from __future__ import annotations

import hashlib
import json
import lzma
import os
import re
import secrets
import shutil
import stat
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, Mapping, Sequence

from texmini import __version__

from .model import (
    FailureKind,
    IntegrityError,
    InvalidArgumentsError,
    MissingProjectFileError,
    OfflineError,
    ProjectLock,
    TexMiniError,
)
from .reporting import Reporter

BUNDLE_SCHEMA_VERSION = 1
BUNDLE_INDEX = "bundle.json"
BUNDLE_LOCK = "texmini.lock"
TLNET_PREFIX = "tlnet/"
RUNTIME_PREFIX = "tinytex/"
# 1980-01-01T00:00:00Z: a fixed, archive-tool-friendly timestamp for every member.
BUNDLE_MTIME = 315532800
CHUNK_SIZE = 1024 * 1024
# The tl-2026.08 database is 2.1 MB compressed and 17.9 MB uncompressed; the
# caps leave ample headroom while refusing decompression bombs.
MAX_TLPDB_BYTES = 256 * 1024 * 1024
MAX_INDEX_BYTES = 16 * 1024 * 1024
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
# texMini platform key -> TeX Live architecture of its binaries.
PLATFORM_ARCHITECTURES: Mapping[str, str] = {
    "darwin": "universal-darwin",
    "linux-x86_64": "x86_64-linux",
    "linux-arm64": "aarch64-linux",
    "linuxmusl-x86_64": "x86_64-linuxmusl",
    "windows-x86_64": "windows",
}
_BASELINE_TLPDB_MEMBERS = frozenset(
    {"TinyTeX/tlpkg/texlive.tlpdb", ".TinyTeX/tlpkg/texlive.tlpdb"}
)


def _integrity(message: str) -> IntegrityError:
    return IntegrityError(
        f"Error: {message}. The archival bundle failed texMini's integrity checks; "
        "nothing was extracted, installed, or compiled. Re-create the bundle with "
        "`texmini bundle` from a trusted copy of the project."
    )


# ---------------------------------------------------------------------------
# Reading bundles


@dataclass(frozen=True)
class MemberDigest:
    size: int
    sha256: str
    sha512: str


class BundleSource:
    """A validated bundle (uncompressed tar archive or extracted directory).

    Members are read on demand; nothing is extracted. ``fetch`` and
    ``fetch_runtime_asset`` copy one member while verifying its digest, so the
    bundle can stand in for a tlnet repository URL anywhere texMini fetches
    a snapshot artifact.

    A tar bundle is read through one file descriptor opened once, so replacing
    the file on disk cannot change what is read. Directory members are opened
    without following links and must be regular files when opened.
    """

    def __init__(self, path: Path, kind: str, members: Mapping[str, tuple], handle=None) -> None:
        self.path = path
        self.kind = kind
        self._members = dict(members)
        self._handle = handle

    # -- construction ----------------------------------------------------

    @classmethod
    def open(cls, path: Path | str) -> "BundleSource":
        # The path the user named may itself be a link; members never may.
        path = Path(os.path.realpath(path))
        if path.is_dir():
            return cls(path, "directory", _directory_members(path))
        if not path.exists():
            raise MissingProjectFileError(f"Error: Archival bundle not found: {path}")
        try:
            handle = open(path, "rb")
        except OSError as error:
            raise _integrity(f"Bundle {path.name} cannot be opened ({error.strerror or error})") from error
        try:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise _integrity(f"Bundle {path.name} is not a regular file")
            members = _tar_members(path, handle)
        except BaseException:
            handle.close()
            raise
        return cls(path, "tar", members, handle)

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> "BundleSource":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except OSError:
            pass

    # -- member access ---------------------------------------------------

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._members))

    def has(self, member: str) -> bool:
        return member in self._members

    def size(self, member: str) -> int:
        return int(self._members[member][1])

    def _chunks(self, member: str) -> Iterable[bytes]:
        if self.kind == "directory":
            yield from self._directory_chunks(member)
            return
        if self._handle is None:
            raise TexMiniError(f"Error: The archival bundle {self.path} is closed.")
        offset, remaining = self._members[member]
        try:
            while remaining > 0:
                chunk = os.pread(self._handle.fileno(), min(CHUNK_SIZE, remaining), offset) \
                    if hasattr(os, "pread") else self._seek_read(offset, min(CHUNK_SIZE, remaining))
                if not chunk:
                    raise _integrity(f"Bundle member {member} is truncated")
                offset += len(chunk)
                remaining -= len(chunk)
                yield chunk
        except OSError as error:
            raise _integrity(
                f"Bundle member {member} cannot be read ({error.strerror or error})"
            ) from error

    def _seek_read(self, offset: int, size: int) -> bytes:
        self._handle.seek(offset)
        return self._handle.read(size)

    def _directory_chunks(self, member: str) -> Iterable[bytes]:
        path, expected_size = self._members[member]
        real_root = os.path.realpath(self.path)
        if os.path.commonpath([real_root, os.path.realpath(path)]) != real_root:
            raise _integrity(f"Bundle member {member} resolves outside the bundle directory")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        flags |= getattr(os, "O_BINARY", 0)
        try:
            if not hasattr(os, "O_NOFOLLOW") and os.path.islink(path):
                raise _integrity(f"Bundle member {member} is a symbolic link")
            descriptor = os.open(path, flags)
        except OSError as error:
            raise _integrity(
                f"Bundle member {member} cannot be opened as a regular file "
                f"({error.strerror or error})"
            ) from error
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise _integrity(f"Bundle member {member} is not a regular file")
            if info.st_size != expected_size:
                raise _integrity(f"Bundle member {member} changed while the bundle was open")
            remaining = info.st_size
            try:
                while remaining > 0:
                    chunk = handle.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise _integrity(f"Bundle member {member} is truncated")
                    remaining -= len(chunk)
                    yield chunk
            except OSError as error:
                raise _integrity(
                    f"Bundle member {member} cannot be read ({error.strerror or error})"
                ) from error

    def digest(self, member: str) -> MemberDigest:
        sha256 = hashlib.sha256()
        sha512 = hashlib.sha512()
        size = 0
        for chunk in self._chunks(member):
            sha256.update(chunk)
            sha512.update(chunk)
            size += len(chunk)
        return MemberDigest(size, sha256.hexdigest(), sha512.hexdigest())

    def read_bytes(self, member: str, *, limit: int | None = None) -> bytes:
        if limit is not None and self.size(member) > limit:
            raise _integrity(
                f"Bundle member {member} is {self.size(member)} bytes, over the "
                f"{limit}-byte limit"
            )
        return b"".join(self._chunks(member))

    def copy(
        self,
        member: str,
        destination: Path,
        *,
        sha256: str | None = None,
        sha512: str | None = None,
    ) -> None:
        """Copy a member to ``destination``, verifying its digest while copying."""
        if not self.has(member):
            raise OfflineError(
                f"Error: The archival bundle {self.path} does not contain {member}, and "
                "downloads are disabled (--offline/--bundle). Re-create the bundle "
                "with `texmini bundle` for this lockfile and platform."
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.parent / f".texmini-bundle-{secrets.token_hex(6)}"
        digest256 = hashlib.sha256()
        digest512 = hashlib.sha512()
        try:
            with open(temporary, "xb") as output:
                for chunk in self._chunks(member):
                    output.write(chunk)
                    digest256.update(chunk)
                    digest512.update(chunk)
            if sha256 is not None and digest256.hexdigest() != sha256:
                raise _integrity(f"SHA-256 mismatch for bundle member {member}")
            if sha512 is not None and digest512.hexdigest() != sha512:
                raise _integrity(f"SHA-512 mismatch for bundle member {member}")
            os.replace(temporary, destination)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def fetch(
        self,
        relative: str,
        destination: Path,
        *,
        sha256: str | None = None,
        sha512: str | None = None,
    ) -> None:
        """tlnet-relative fetch; lets a bundle replace a repository URL."""
        self.copy(TLNET_PREFIX + relative, destination, sha256=sha256, sha512=sha512)

    def has_runtime_asset(self, filename: str) -> bool:
        return self.has(RUNTIME_PREFIX + filename)

    def fetch_runtime_asset(self, filename: str, destination: Path, *, sha256: str) -> None:
        member = RUNTIME_PREFIX + filename
        if not self.has(member):
            raise OfflineError(
                f"Error: The archival bundle {self.path} does not contain the pinned "
                f"TinyTeX archive {filename}, and downloads are disabled. Re-create the "
                "bundle with `texmini bundle --include-runtime`, or install the runtime "
                "while online with `texmini install-tinytex`."
            )
        self.copy(member, destination, sha256=sha256)


def _tar_members(path: Path, handle) -> dict[str, tuple[int, int]]:
    from .view import classify_tar_members

    label = f"archival bundle {path.name}"
    try:
        handle.seek(0)
        with tarfile.open(fileobj=handle, mode="r:") as archive:
            members = archive.getmembers()
    except tarfile.CompressionError as error:
        raise _integrity(f"{path.name} is not an uncompressed tar archive ({error})") from error
    except (tarfile.TarError, OSError, EOFError) as error:
        raise _integrity(
            f"{path.name} is not a readable uncompressed tar archive or bundle directory "
            f"({error})"
        ) from error
    classified = classify_tar_members(
        members, False, label=label, violation=_integrity, skip_tlpobj=False
    )
    if classified.links:
        raise _integrity(f"Link member in {label}: {classified.links[0][2].name}")
    result: dict[str, tuple[int, int]] = {}
    for relative, member in classified.files:
        if member.issparse():
            raise _integrity(f"Unsupported entry in {label}: {member.name}")
        result[relative] = (member.offset_data, member.size)
    return result


def _directory_members(root: Path) -> dict[str, tuple[Path, int]]:
    from .view import _safe_relative

    result: dict[str, tuple[Path, int]] = {}

    def walk_error(error: OSError) -> None:
        raise _integrity(
            f"Bundle directory entry {error.filename} cannot be read "
            f"({error.strerror or error})"
        )

    for directory, children, names in os.walk(root, followlinks=False, onerror=walk_error):
        for child in children:
            if (Path(directory) / child).is_symlink():
                relative = (Path(directory) / child).relative_to(root).as_posix()
                raise _integrity(f"Link in archival bundle directory: {relative}")
        for name in names:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                raise _integrity(f"Link in archival bundle directory: {relative}")
            if not stat.S_ISREG(info.st_mode):
                raise _integrity(f"Unsupported entry in archival bundle directory: {relative}")
            if not _safe_relative(relative):
                raise _integrity(f"Unsafe path in archival bundle directory: {relative}")
            result[relative] = (path, info.st_size)
    return result


@dataclass(frozen=True)
class VerifiedBundle:
    source: BundleSource
    index: Mapping[str, object]
    snapshot: Mapping
    runtime_assets: frozenset[str]


def _decompress_tlpdb(data: bytes, member: str) -> bytes:
    """Decompress the database with a hard output cap (no decompression bombs)."""
    decompressor = lzma.LZMADecompressor()
    try:
        output = decompressor.decompress(data, max_length=MAX_TLPDB_BYTES)
    except lzma.LZMAError as error:
        raise _integrity(f"Bundle member {member} could not be decompressed") from error
    if not decompressor.eof:
        if len(output) >= MAX_TLPDB_BYTES or not decompressor.needs_input:
            raise _integrity(
                f"Bundle member {member} decompresses to more than {MAX_TLPDB_BYTES} bytes"
            )
        raise _integrity(f"Bundle member {member} is truncated")
    return output


def verify_bundle(source: BundleSource, lock: ProjectLock, manifest) -> VerifiedBundle:
    """Verify every bundle member against the project's lock before any use.

    Trust anchors: ``lock.tlpdb_sha256`` and ``lock.snapshot_id`` (from the
    project, never from the bundle) and the packaged runtime manifest.
    """
    from .view import parse_tlpdb

    if lock.tlpdb_sha256 is None:
        raise TexMiniError(
            "Error: texmini.lock does not pin tlpdb_sha256, so an archival bundle "
            "cannot be verified. Regenerate the lockfile with `texmini --lock`."
        )
    if not source.has(BUNDLE_INDEX):
        raise _integrity(f"The bundle has no {BUNDLE_INDEX}")
    try:
        index = json.loads(
            source.read_bytes(BUNDLE_INDEX, limit=MAX_INDEX_BYTES).decode("utf-8")
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise _integrity(f"Bundle member {BUNDLE_INDEX} is not valid JSON") from error
    if not isinstance(index, dict) or index.get("schema_version") != BUNDLE_SCHEMA_VERSION:
        raise _integrity(f"Bundle member {BUNDLE_INDEX} has an unsupported schema")
    if index.get("snapshot_id") != lock.snapshot_id or index.get("tlpdb_sha256") != lock.tlpdb_sha256:
        raise _integrity(
            f"Bundle member {BUNDLE_INDEX} describes snapshot "
            f"'{index.get('snapshot_id')}' with database {index.get('tlpdb_sha256')}, "
            f"but texmini.lock pins snapshot '{lock.snapshot_id}' with database "
            f"{lock.tlpdb_sha256}"
        )
    listed = index.get("members")
    if not isinstance(listed, list) or not all(
        isinstance(item, dict) and isinstance(item.get("path"), str) for item in listed
    ):
        raise _integrity(f"Bundle member {BUNDLE_INDEX} has no valid member list")
    for item in listed:
        size, sha256 = item.get("size"), item.get("sha256")
        if (
            type(size) is not int
            or size < 0
            or not isinstance(sha256, str)
            or not _SHA256_HEX.fullmatch(sha256)
        ):
            raise _integrity(
                f"Bundle member {item['path']} has a malformed {BUNDLE_INDEX} entry "
                "(size must be an integer and sha256 a lowercase hex digest)"
            )
    listed_by_path = {item["path"]: item for item in listed}
    if len(listed_by_path) != len(listed):
        raise _integrity(f"Bundle member {BUNDLE_INDEX} lists a member twice")
    present = set(source.names) - {BUNDLE_INDEX}
    for path in sorted(present - set(listed_by_path)):
        raise _integrity(f"Unexpected bundle member {path} (not listed in {BUNDLE_INDEX})")
    for path in sorted(set(listed_by_path) - present):
        raise _integrity(f"Bundle member {path} listed in {BUNDLE_INDEX} is missing")

    tlpdb_member = TLNET_PREFIX + lock.tlpdb_path
    if tlpdb_member not in present:
        raise _integrity(f"The bundle has no package database ({tlpdb_member})")
    # The database is read exactly once; the bytes that are hashed are the
    # bytes that are decompressed and parsed.
    tlpdb_bytes = source.read_bytes(tlpdb_member, limit=MAX_TLPDB_BYTES)
    digests: dict[str, MemberDigest] = {
        tlpdb_member: MemberDigest(
            len(tlpdb_bytes),
            hashlib.sha256(tlpdb_bytes).hexdigest(),
            hashlib.sha512(tlpdb_bytes).hexdigest(),
        )
    }
    for name in sorted(present - {tlpdb_member}):
        digests[name] = source.digest(name)
    for name in sorted(digests):
        digest, item = digests[name], listed_by_path[name]
        if item.get("size") != digest.size or item.get("sha256") != digest.sha256:
            raise _integrity(f"Bundle member {name} does not match its {BUNDLE_INDEX} entry")
    if digests[tlpdb_member].sha256 != lock.tlpdb_sha256:
        raise _integrity(
            f"SHA-256 mismatch for bundle member {tlpdb_member}: texmini.lock pins "
            f"{lock.tlpdb_sha256}"
        )
    data = _decompress_tlpdb(tlpdb_bytes, tlpdb_member) if tlpdb_member.endswith(".xz") else tlpdb_bytes
    snapshot = parse_tlpdb(data.decode("utf-8", errors="replace"))
    # A container is allowed if it is a locked package or one of its
    # ``<name>.<arch>`` companions that exists in the pinned snapshot (its
    # SHA-512 is then checked against that snapshot). Companions are not
    # limited to a fixed architecture list: `texmini bundle` includes one for
    # every architecture a platform's baseline records.
    locked_names = {locked.name for locked in lock.packages}

    def is_allowed(package_name: str) -> bool:
        if package_name in locked_names:
            return True
        stem, dot, arch = package_name.rpartition(".")
        return bool(dot) and bool(arch) and stem in locked_names

    from .runtime import resolve_snapshot_manifest

    target_manifest = resolve_snapshot_manifest(lock.snapshot_id, manifest) or manifest
    assets = {asset.filename: asset for asset in target_manifest.assets.values()}
    runtime_assets: set[str] = set()
    for name, digest in digests.items():
        if name in {BUNDLE_LOCK, tlpdb_member}:
            continue
        pure = PurePosixPath(name)
        if name.startswith(TLNET_PREFIX + "archive/") and len(pure.parts) == 3 and pure.name.endswith(".tar.xz"):
            package_name = pure.name[: -len(".tar.xz")]
            package = snapshot.get(package_name)
            if not is_allowed(package_name) or package is None or package.container_sha512 is None:
                raise _integrity(
                    f"Unexpected bundle member {name} (not a locked package of this snapshot)"
                )
            if digest.sha512 != package.container_sha512:
                raise _integrity(
                    f"SHA-512 mismatch for bundle member {name}: the pinned snapshot "
                    "database records a different container checksum"
                )
            continue
        if name.startswith(RUNTIME_PREFIX) and len(pure.parts) == 2:
            asset = assets.get(pure.name)
            if asset is None:
                raise _integrity(f"Unexpected bundle member {name} (not a pinned TinyTeX archive)")
            if digest.sha256 != asset.sha256:
                raise _integrity(
                    f"SHA-256 mismatch for bundle member {name}: the runtime manifest "
                    f"pins {asset.sha256}"
                )
            runtime_assets.add(pure.name)
            continue
        raise _integrity(f"Unexpected bundle member {name}")
    return VerifiedBundle(source, index, snapshot, frozenset(runtime_assets))


# ---------------------------------------------------------------------------
# Baselines of other platforms


def read_asset_baseline_tlpdb(archive: Path, asset_format: str, reporter: Reporter) -> str:
    """Return the package database of a verified TinyTeX archive.

    tar.xz archives are stream-read through the TinyTeX archive member
    validation, stopping at the single database member. Windows archives are
    7-Zip self-extracting executables that only run on Windows.
    """
    from .runtime import _extract_tinytex_windows_sfx, validate_tinytex_archive_member

    if asset_format == "tar.xz":
        try:
            with tarfile.open(archive, mode="r|xz") as stream:
                for member in stream:
                    validate_tinytex_archive_member(member)
                    name = member.name.replace("\\", "/")
                    if name in _BASELINE_TLPDB_MEMBERS and member.isreg():
                        handle = stream.extractfile(member)
                        if handle is None:
                            break
                        return handle.read().decode("utf-8", errors="replace")
        except (tarfile.TarError, OSError, EOFError, lzma.LZMAError) as error:
            raise TexMiniError(
                f"Error: Could not read the package database from {archive.name} ({error})."
            ) from error
        raise TexMiniError(f"Error: {archive.name} has no TinyTeX package database.")
    if sys.platform != "win32":
        raise TexMiniError(
            f"Error: Cannot read the TinyTeX baseline of {archive.name} on this host: "
            "it is a 7-Zip self-extracting Windows executable. Run "
            "`texmini bundle --platform windows-x86_64` on Windows."
        )
    with tempfile.TemporaryDirectory(prefix="texmini-baseline-") as temporary:
        payload = Path(temporary) / "payload"
        payload.mkdir()
        extracted = _extract_tinytex_windows_sfx(archive, payload, reporter)
        return (extracted / "tlpkg" / "texlive.tlpdb").read_text(
            encoding="utf-8", errors="replace"
        )


# ---------------------------------------------------------------------------
# Creating bundles


@dataclass(frozen=True)
class BundleResult:
    output: Path
    format: str
    sha256: str
    size: int
    index: Mapping[str, object]


def _file_digests(path: Path) -> MemberDigest:
    sha256 = hashlib.sha256()
    sha512 = hashlib.sha512()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK_SIZE), b""):
            sha256.update(chunk)
            sha512.update(chunk)
            size += len(chunk)
    return MemberDigest(size, sha256.hexdigest(), sha512.hexdigest())


def _cached_container(state_dir: Path, repository: str, package) -> Path:
    from .view import fetch_artifact

    cache = state_dir / "archives" / f"{package.container_sha512}.tar.xz"
    if cache.is_file() and not cache.is_symlink():
        if _file_digests(cache).sha512 == package.container_sha512:
            return cache
        cache.unlink()
    cache.parent.mkdir(parents=True, exist_ok=True)
    fetch_artifact(
        repository, f"archive/{package.name}.tar.xz", cache, sha512=package.container_sha512
    )
    return cache


def _cached_asset(state_dir: Path, manifest, platform_key: str, reporter: Reporter) -> Path:
    from .runtime import _download_runtime_asset

    asset = manifest.assets[platform_key]
    cache = state_dir / "assets" / f"{asset.sha256}-{asset.filename}"
    if cache.is_file() and not cache.is_symlink():
        if _file_digests(cache).sha256 == asset.sha256:
            return cache
        cache.unlink()
    cache.parent.mkdir(parents=True, exist_ok=True)
    reporter.status(f"Fetching the pinned TinyTeX archive {asset.filename}...")
    _download_runtime_asset(manifest, asset, cache, reporter)
    if _file_digests(cache).sha256 != asset.sha256:
        cache.unlink(missing_ok=True)
        raise IntegrityError(f"Error: SHA-256 integrity check failed for {asset.filename}.")
    return cache


def _tar_layout(files: Sequence[tuple[str, Path]]) -> tuple[dict[str, Path], set[str]]:
    by_name = dict(files)
    if len(by_name) != len(files):
        raise TexMiniError("Error: Duplicate bundle member.")
    directories: set[str] = set()
    for name in by_name:
        for parent in PurePosixPath(name).parents:
            if parent.as_posix() != ".":
                directories.add(parent.as_posix())
    return by_name, directories


def _write_tar(files: Sequence[tuple[str, Path]], target: Path) -> None:
    """Write the deterministic ustar archive to ``target`` (a new file).

    Paths longer than 100 bytes use ustar's standard prefix field, which
    Python's writer fills deterministically; a final path component over 100
    bytes cannot be stored and is refused. (No container in snapshot
    tl-2026.08 comes close: the longest member path is 64 bytes.)
    """
    by_name, directories = _tar_layout(files)
    with open(target, "xb") as raw, tarfile.open(
        fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT
    ) as archive:
        for name in sorted(set(by_name) | directories):
            info = tarfile.TarInfo(name)
            info.mtime = BUNDLE_MTIME
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            try:
                if name in directories:
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    archive.addfile(info)
                    continue
                source = by_name[name]
                info.mode = 0o644
                info.size = source.stat().st_size
                with source.open("rb") as handle:
                    archive.addfile(info, handle)
            except ValueError as error:
                raise TexMiniError(
                    f"Error: Bundle member {name} cannot be stored in a ustar archive ({error})."
                ) from error


def _write_tree(files: Sequence[tuple[str, Path]], target: Path) -> None:
    target.mkdir()
    for name, source in sorted(files):
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        destination.chmod(0o644)


def _output_error(output: Path, error: OSError) -> TexMiniError:
    return TexMiniError(
        f"Error: Could not write the bundle to {output} "
        f"({error.strerror or error}). Choose a writable path and retry."
    )


def _discard_path(path: Path) -> None:
    from .view import remove_tree

    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        remove_tree(path)


def check_bundle_output(output: Path, fmt: str) -> None:
    """Refuse to overwrite anything that is not itself a texMini bundle."""
    if not output.exists() and not output.is_symlink():
        return
    replaceable = False
    if not output.is_symlink():
        if fmt == "directory" and output.is_dir() and not any(output.iterdir()):
            return
        kind_matches = output.is_file() if fmt == "tar" else output.is_dir()
        if kind_matches:
            try:
                with BundleSource.open(output) as existing:
                    replaceable = existing.has(BUNDLE_INDEX)
            except TexMiniError:
                replaceable = False
    if not replaceable:
        raise TexMiniError(
            f"Error: {output} already exists and is not a texMini bundle"
            f"{' archive' if fmt == 'tar' else ' directory'}. Remove it or choose "
            "another output path."
        )


def write_deterministic_tar(files: Sequence[tuple[str, Path]], output: Path) -> str:
    """Write an uncompressed ustar archive whose bytes depend only on content.

    Members are sorted, with explicit parent directories; every member has the
    same mtime, owner, and mode. An existing ``output`` is replaced only if it
    is a texMini bundle. Returns the archive's SHA-256. Nothing is left behind
    on failure.
    """
    check_bundle_output(output, "tar")
    temporary = output.parent / f".{output.name}.tmp-{secrets.token_hex(6)}"
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        _write_tar(files, temporary)
        os.replace(temporary, output)
    except OSError as error:
        _discard_path(temporary)
        raise _output_error(output, error) from error
    except BaseException:
        _discard_path(temporary)
        raise
    return _file_digests(output).sha256


def _publish(temporary: Path, output: Path, fmt: str) -> None:
    check_bundle_output(output, fmt)
    if fmt == "tar":
        os.replace(temporary, output)
        return
    if output.exists():
        trash = output.parent / f".{output.name}.trash-{secrets.token_hex(6)}"
        os.rename(output, trash)
        try:
            os.rename(temporary, output)
        except BaseException:
            os.rename(trash, output)
            raise
        _discard_path(trash)
    else:
        os.rename(temporary, output)


def default_bundle_path(tex_file: Path) -> Path:
    tex_file = Path(tex_file).resolve()
    return tex_file.parent / f"{tex_file.stem}-texmini-bundle.tar"


def create_bundle(
    tex_file: Path | str,
    output: Path | None = None,
    *,
    platforms: Sequence[str] | None = None,
    include_runtime: bool = False,
    reporter: Reporter | None = None,
) -> BundleResult:
    """Export the locked TeX closure of ``tex_file`` as an archival bundle."""
    from .lockfile import load_lockfile, lockfile_path, serialize_lockfile
    from .runtime import (
        effective_repository,
        load_runtime_manifest,
        read_runtime_metadata,
        resolve_snapshot_manifest,
        tinytex_platform_key,
        tinytex_root,
    )
    from .view import (
        _available_architectures,
        ensure_state_dir_writable,
        load_baseline,
        load_snapshot_tlpdb,
        non_baseline_locked_packages,
        parse_tlpdb,
        required_snapshot_packages,
        runtime_state_dir,
    )

    reporter = reporter or Reporter()
    tex_file = Path(tex_file)
    lock = load_lockfile(lockfile_path(tex_file))
    if lock.tlpdb_sha256 is None:
        raise TexMiniError(
            "Error: texmini.lock does not pin tlpdb_sha256, so its packages cannot be "
            "bundled verifiably. Regenerate the lockfile with `texmini --lock`.",
            kind=FailureKind.LOCK_DRIFT,
        )
    default_manifest = load_runtime_manifest()
    manifest = resolve_snapshot_manifest(lock.snapshot_id, default_manifest)
    if manifest is None:
        known = ", ".join(default_manifest.known_snapshots)
        raise TexMiniError(
            f"Error: texmini.lock requires snapshot '{lock.snapshot_id}', but this "
            f"texMini provides '{default_manifest.snapshot_id}' (known snapshots: {known}). Run "
            f"`uvx texmini=={lock.texmini_version} bundle ...` instead.",
            kind=FailureKind.LOCK_DRIFT,
        )
    selected = sorted(set(platforms or [tinytex_platform_key()]))
    unknown = [key for key in selected if key not in PLATFORM_ARCHITECTURES]
    if unknown:
        raise InvalidArgumentsError(
            f"Error: Unknown platform {unknown[0]}; choose from "
            f"{', '.join(sorted(PLATFORM_ARCHITECTURES))}."
        )
    output = Path(output) if output is not None else default_bundle_path(tex_file)
    fmt = "tar" if output.suffix == ".tar" else "directory"
    check_bundle_output(output, fmt)

    root = tinytex_root(lock.snapshot_id)
    state_dir = runtime_state_dir(root)
    ensure_state_dir_writable(state_dir, root)
    repository = effective_repository(manifest, lock.repository)
    snapshot = load_snapshot_tlpdb(
        state_dir, repository, lock.tlpdb_sha256, lock.tlpdb_path, reporter
    )
    tlpdb_cache = state_dir / "tlpdb" / f"{lock.tlpdb_sha256}-{PurePosixPath(lock.tlpdb_path).name}"
    metadata = read_runtime_metadata(root) or {}
    installed_platform = str(metadata.get("platform") or "")

    platform_index: dict[str, dict[str, object]] = {}
    required: dict[str, object] = {}
    assets: dict[str, Path] = {}
    for key in selected:
        record = load_baseline(root, state_dir, key) if key == installed_platform else None
        if record is not None:
            baseline_text = record.tlpdb_text
            baseline_packages = record.packages
            architectures = tuple(record.architectures)
        else:
            assets[key] = _cached_asset(state_dir, manifest, key, reporter)
            baseline_text = read_asset_baseline_tlpdb(
                assets[key], manifest.assets[key].format, reporter
            )
            baseline_packages = parse_tlpdb(baseline_text)
            architectures = _available_architectures(baseline_packages)
        architecture = PLATFORM_ARCHITECTURES[key]
        # Companions are chosen from the architectures recorded in this
        # platform's own baseline database: exactly the set a locked build of
        # that platform requires (view.resolve_locked_packages).
        extra = non_baseline_locked_packages(baseline_packages, lock)
        packages = required_snapshot_packages(extra, snapshot, architectures, lock)
        for package in packages:
            required[package.name] = package
        platform_index[key] = {
            "architecture": architecture,
            "baseline_tlpdb_sha256": hashlib.sha256(baseline_text.encode("utf-8")).hexdigest(),
            "packages": sorted(locked.name for locked in extra),
            "containers": sorted(package.name for package in packages),
            "runtime": manifest.assets[key].filename if include_runtime else None,
        }

    with tempfile.TemporaryDirectory(prefix="texmini-bundle-") as temporary:
        staging = Path(temporary)
        files: list[tuple[str, Path]] = []
        members: list[dict[str, object]] = []

        def add(name: str, path: Path, kind: str, **extra: object) -> None:
            digest = _file_digests(path)
            files.append((name, path))
            entry: dict[str, object] = {
                "path": name, "kind": kind, "size": digest.size, "sha256": digest.sha256,
            }
            if kind == "container":
                entry["sha512"] = digest.sha512
            entry.update(extra)
            members.append(entry)

        lock_copy = staging / BUNDLE_LOCK
        lock_text = serialize_lockfile(lock)
        lock_copy.write_bytes(lock_text.encode("utf-8"))
        add(BUNDLE_LOCK, lock_copy, "lock")
        add(TLNET_PREFIX + lock.tlpdb_path, tlpdb_cache, "tlpdb")
        if required:
            from .view import fetch_in_parallel

            ordered_names = sorted(required)
            reporter.status(
                f"Collecting {len(ordered_names)} verified package containers: "
                f"{', '.join(ordered_names)}"
            )
            fetched_paths = fetch_in_parallel(
                [required[name] for name in ordered_names],
                lambda pkg: _cached_container(state_dir, repository, pkg),
            )
            for name, path in zip(ordered_names, fetched_paths):
                package = required[name]
                add(
                    f"{TLNET_PREFIX}archive/{name}.tar.xz", path, "container",
                    package=name, revision=package.revision,
                )
        if include_runtime:
            for key in selected:
                path = assets.get(key) or _cached_asset(state_dir, manifest, key, reporter)
                add(RUNTIME_PREFIX + manifest.assets[key].filename, path, "runtime", platform=key)

        index = {
            "schema_version": BUNDLE_SCHEMA_VERSION,
            "created_by": f"texmini {__version__}",
            "snapshot_id": lock.snapshot_id,
            "tlpdb_sha256": lock.tlpdb_sha256,
            "tlpdb_path": lock.tlpdb_path,
            "repository": lock.repository,
            "engine": lock.engine,
            "lock_sha256": hashlib.sha256(lock_text.encode("utf-8")).hexdigest(),
            "platforms": platform_index,
            "runtime_included": include_runtime,
            "members": sorted(members, key=lambda item: str(item["path"])),
        }
        index_path = staging / BUNDLE_INDEX
        index_path.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        files.append((BUNDLE_INDEX, index_path))

        temporary = output.parent / f".{output.name}.tmp-{secrets.token_hex(6)}"
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            if fmt == "tar":
                _write_tar(files, temporary)
            else:
                _write_tree(files, temporary)
            # Self-verification: the written bundle must pass exactly the
            # checks an offline build applies before it is published.
            with BundleSource.open(temporary) as written:
                verify_bundle(written, lock, manifest)
            _publish(temporary, output, fmt)
        except OSError as error:
            _discard_path(temporary)
            raise _output_error(output, error) from error
        except BaseException:
            _discard_path(temporary)
            raise
        if fmt == "tar":
            sha256 = _file_digests(output).sha256
            size = output.stat().st_size
        else:
            sha256 = _file_digests(output / BUNDLE_INDEX).sha256
            size = sum(path.stat().st_size for _, path in files)
    if not include_runtime:
        reporter.status(
            "Note: This bundle does not contain the TinyTeX runtime; an offline build "
            "needs an installed runtime for this snapshot. Add --include-runtime for a "
            "fully air-gapped archive."
        )
    return BundleResult(output, fmt, sha256, size, index)
