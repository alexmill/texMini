"""Build receipts: a canonical record of what a locked reproducible build read.

A receipt (``<jobname>.receipt.json`` beside the document) records the SHA-256
of every project file the build read, the TeX closure (snapshot, database,
lockfile digest, package revisions, view key), the build settings that
change PDF bytes (engine, latexmk arguments, SOURCE_DATE_EPOCH), where it was
built (platform key, optional container image), and the PDF's SHA-256.

Inputs are classified only from the structure of the TeX recorder file
(``.fls``) and latexmk's database (``.fdb_latexmk``); no log text is parsed.

The receipt is deterministic: paths are POSIX, relative to the document's
directory, and NFC-normalized; there are no timestamps, host names, user
names, or absolute paths. Building the same project twice, anywhere on the
same platform, writes byte-identical receipts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence

from .model import BuildLayout, ProjectLock, TexMiniError

RECEIPT_SCHEMA_VERSION = 1
RECEIPT_SUFFIX = ".receipt.json"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_EPOCH = re.compile(r"[0-9]{1,12}")
PLATFORM_KEYS = frozenset(
    {"darwin", "linux-x86_64", "linux-arm64", "linuxmusl-x86_64", "windows-x86_64"}
)
_FDB_RULE = re.compile(r'^\["([^"\n]*)"\]')
_FDB_INPUT = re.compile(r'^"([^"\n]+)"\s+\S+\s+\S+\s+\S+\s+"([^"\n]*)"$')
_FDB_NAME = re.compile(r'^"([^"\n]+)"$')
# fdb_latexmk sections whose entries the build itself writes.
_FDB_GENERATED_SECTIONS = {"(generated)", "(rewritten before read)"}
LATEXMKRC_NAMES = (".latexmkrc", "latexmkrc")


@dataclass(frozen=True)
class Receipt:
    texmini_version: str
    document: str
    jobname: str
    latexmk_args: tuple[str, ...]
    latexmkrc: str | None
    engine: str
    shell_escape: bool
    snapshot_id: str
    tlpdb_sha256: str | None
    lock_sha256: str
    packages: tuple[tuple[str, int | None], ...]
    source_date_epoch: str
    platform: str
    container: tuple[tuple[str, str], ...] | None
    view_key: str | None
    inputs: tuple[tuple[str, str], ...]
    pdf: str
    pdf_sha256: str
    host_leaks: tuple[str, ...] = ()
    schema_version: int = RECEIPT_SCHEMA_VERSION

    @property
    def input_map(self) -> dict[str, str]:
        return dict(self.inputs)

    @property
    def container_map(self) -> dict[str, str] | None:
        return dict(self.container) if self.container is not None else None

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "texmini_version": self.texmini_version,
            "document": self.document,
            "jobname": self.jobname,
            "latexmk_args": list(self.latexmk_args),
            "latexmkrc": self.latexmkrc,
            "engine": self.engine,
            "shell_escape": self.shell_escape,
            "snapshot_id": self.snapshot_id,
            "tlpdb_sha256": self.tlpdb_sha256,
            "lock_sha256": self.lock_sha256,
            "packages": dict(self.packages),
            "source_date_epoch": self.source_date_epoch,
            "platform": self.platform,
            "container": self.container_map,
            "view_key": self.view_key,
            "host_leaks": list(self.host_leaks),
            "inputs": dict(self.inputs),
            "pdf": self.pdf,
            "pdf_sha256": self.pdf_sha256,
        }


# ---------------------------------------------------------------------------
# Paths


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def default_receipt_path(tex_file: str | Path, jobname: str | None = None) -> Path:
    source = Path(tex_file)
    return source.resolve().parent / f"{jobname or source.stem}{RECEIPT_SUFFIX}"


def project_boundary(directory: Path) -> Path:
    """The nearest ancestor holding ``.git`` (a lexical check), else ``directory``."""
    directory = Path(os.path.abspath(directory))
    for candidate in (directory, *directory.parents):
        if (candidate / ".git").exists():
            return candidate
    return directory


def _posix_relative(path: str, base: str) -> str:
    relative = os.path.relpath(path, base)
    return unicodedata.normalize("NFC", PurePosixPath(*Path(relative).parts).as_posix())


def _within(path: str, root: str) -> bool:
    try:
        common = os.path.commonpath([path, root])
    except ValueError:
        return False
    # ntpath.commonpath compares case-insensitively but returns the first
    # argument's spelling; normcase is the identity on POSIX.
    return os.path.normcase(common) == os.path.normcase(root)


def _case_mismatch(path: str, boundary: str) -> str | None:
    """Return the on-disk spelling when ``path`` matches only case-insensitively."""
    relative = os.path.relpath(path, boundary)
    current = boundary
    actual_parts: list[str] = []
    mismatch = False
    for part in Path(relative).parts:
        if part in {".", ".."}:
            current = os.path.normpath(os.path.join(current, part))
            actual_parts.append(part)
            continue
        try:
            names = os.listdir(current)
        except OSError:
            return None
        if part not in names:
            folded = [name for name in names if name.casefold() == part.casefold()]
            if len(folded) != 1:
                return None
            part_on_disk = folded[0]
            mismatch = True
        else:
            part_on_disk = part
        actual_parts.append(part_on_disk)
        current = os.path.join(current, part_on_disk)
    return os.path.join(boundary, *actual_parts) if mismatch else None


# ---------------------------------------------------------------------------
# Recorded inputs


@dataclass
class RecordedFiles:
    base: str
    inputs: list[str] = field(default_factory=list)
    generated: set[str] = field(default_factory=set)


def read_recorded_files(layout: BuildLayout) -> RecordedFiles:
    """Absolute, lexically normalized paths from ``.fls`` and ``.fdb_latexmk``.

    Generated files are ``.fls`` OUTPUT entries, entries in the database's
    generated sections, and rule inputs that another rule produced (a
    non-empty from-rule field: ``.aux``, ``.toc``, ``.bbl`` when bibtex ran).
    """
    source_dir = os.path.abspath(os.fspath(layout.source.parent))
    fls_path = layout.aux_dir / f"{layout.jobname}.fls"
    fdb_path = layout.aux_dir / f"{layout.jobname}.fdb_latexmk"
    lines = (
        fls_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if fls_path.is_file()
        else []
    )
    base = next(
        (line[4:].strip() for line in lines if line.startswith("PWD ") and os.path.isabs(line[4:].strip())),
        os.path.realpath(source_dir),
    )
    recorded = RecordedFiles(base=os.path.normpath(base))

    def absolute(name: str) -> str:
        return os.path.normpath(os.path.join(recorded.base, name))

    for line in lines:
        kind, separator, name = line.partition(" ")
        name = name.strip()
        if not separator or not name:
            continue
        if kind == "INPUT":
            recorded.inputs.append(absolute(name))
        elif kind == "OUTPUT":
            recorded.generated.add(absolute(name))

    if fdb_path.is_file():
        section: str | None = None
        for line in fdb_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if _FDB_RULE.match(stripped):
                section = None
                continue
            if stripped.startswith("("):
                section = stripped
                continue
            if section in _FDB_GENERATED_SECTIONS:
                match = _FDB_NAME.fullmatch(stripped)
                if match:
                    recorded.generated.add(absolute(match.group(1)))
                continue
            match = _FDB_INPUT.fullmatch(stripped)
            if match:
                path = absolute(match.group(1))
                if match.group(2):
                    recorded.generated.add(path)
                else:
                    recorded.inputs.append(path)
    xdv_path = layout.aux_dir / f"{layout.jobname}.xdv"
    if xdv_path.is_file():
        from .fonts import xdv_native_font_paths

        for font_path in xdv_native_font_paths(xdv_path):
            recorded.inputs.append(absolute(font_path))
    return recorded


def collect_project_inputs(
    layout: BuildLayout,
    managed_roots: Iterable[Path],
    *,
    extra_files: Sequence[Path] = (),
) -> tuple[str, dict[str, str]]:
    """Return the document directory used as the path base, and ``{path: sha256}``.

    Raises ``TexMiniError`` naming every input outside the project boundary
    (the nearest ``.git`` ancestor, else the document directory) and every
    input whose recorded spelling matches the file on disk only by case.
    """
    recorded = read_recorded_files(layout)
    base = recorded.base
    boundary = os.fspath(project_boundary(Path(base)))
    real_boundary = os.path.realpath(boundary)
    managed: list[str] = []
    for root in managed_roots:
        root_path = os.path.abspath(os.fspath(root))
        managed.append(os.path.normpath(root_path))
        managed.append(os.path.normpath(os.path.realpath(root_path)))
    generated = set(recorded.generated)
    generated.update(os.path.realpath(path) for path in recorded.generated)

    candidates = list(dict.fromkeys([*recorded.inputs, *(os.path.realpath(p) for p in extra_files)]))
    inputs: dict[str, str] = {}
    external: list[str] = []
    case_errors: list[str] = []
    for path in candidates:
        if path in generated:
            continue
        if any(_within(path, root) for root in managed):
            continue
        if not os.path.isfile(path):
            continue  # directories, and files the build removed again
        resolved = os.path.realpath(path)
        if resolved in generated or any(_within(resolved, root) for root in managed):
            continue
        if not _within(path, boundary) or not _within(resolved, real_boundary):
            external.append(
                path if not _within(path, boundary) else f"{path} (symlink to {resolved})"
            )
            continue
        on_disk = _case_mismatch(path, boundary)
        if on_disk is not None:
            case_errors.append(
                f"{_posix_relative(path, base)} (on disk: {_posix_relative(on_disk, base)})"
            )
            continue
        inputs[_posix_relative(path, base)] = sha256_file(Path(path))

    problems: list[str] = []
    if external:
        problems.append(
            "the build read files outside the project "
            f"({boundary}): " + ", ".join(sorted(external))
            + ". Move them into the project so the receipt can record them"
        )
    if case_errors:
        problems.append(
            "these inputs match files only case-insensitively and would fail on a "
            "case-sensitive filesystem: " + ", ".join(sorted(case_errors))
            + ". Use the exact file name in the document"
        )
    if problems:
        raise TexMiniError("Error: Cannot write a build receipt: " + "; ".join(problems) + ".")
    return base, inputs


def latexmkrc_in_effect(cwd: Path) -> Path | None:
    """The project rc file a locked build reads (see build.locked_latexmk_rc_args)."""
    for name in LATEXMKRC_NAMES:
        candidate = cwd / name
        if candidate.is_file():
            return candidate
    return None


def recorded_latexmk_args(latexmk_args: Sequence[str], tex_file: str) -> tuple[str, ...]:
    """The pass-through latexmk arguments a receipt replays (without the document)."""
    from .latexmk_policy import check_receipt_latexmk_args

    document = os.path.normpath(tex_file)
    return check_receipt_latexmk_args(
        [arg for arg in latexmk_args if os.path.normpath(arg) != document]
    )


def build_receipt(
    *,
    layout: BuildLayout,
    lock: ProjectLock,
    lock_path: Path,
    latexmk_args: Sequence[str],
    tex_file: str,
    engine: str,
    source_date_epoch: str,
    platform: str,
    view_key: str | None,
    managed_roots: Iterable[Path],
    latexmkrc: Path | None = None,
    container: dict[str, str] | None = None,
    texmini_version: str | None = None,
) -> Receipt:
    if texmini_version is None:
        from texmini import __version__ as texmini_version
    extra = [latexmkrc] if latexmkrc is not None else []
    base, inputs = collect_project_inputs(layout, managed_roots, extra_files=extra)
    pdf_path = os.path.abspath(os.fspath(layout.pdf_path))
    # The PDF path in the receipt is relative to the document directory as the
    # build saw it (the .fls PWD), so resolve a lexical cwd-relative path first.
    pdf_relative = _posix_relative(os.path.realpath(pdf_path), os.path.realpath(base))
    return Receipt(
        texmini_version=texmini_version,
        document=unicodedata.normalize("NFC", Path(tex_file).name),
        jobname=layout.jobname,
        latexmk_args=recorded_latexmk_args(latexmk_args, tex_file),
        latexmkrc=(
            _posix_relative(os.path.realpath(latexmkrc), base) if latexmkrc is not None else None
        ),
        engine=engine,
        shell_escape=lock.shell_escape,
        snapshot_id=lock.snapshot_id,
        tlpdb_sha256=lock.tlpdb_sha256,
        lock_sha256=sha256_file(lock_path),
        packages=tuple(sorted((p.name, p.revision) for p in lock.packages)),
        source_date_epoch=source_date_epoch,
        platform=platform,
        container=tuple(sorted(container.items())) if container else None,
        view_key=view_key,
        inputs=tuple(sorted(inputs.items())),
        pdf=pdf_relative,
        pdf_sha256=sha256_file(Path(pdf_path)),
    )


# ---------------------------------------------------------------------------
# Serialization


def serialize_receipt(receipt: Receipt) -> str:
    return json.dumps(receipt.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write_receipt(path: Path, receipt: Receipt) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    try:
        temporary.write_bytes(serialize_receipt(receipt).encode("utf-8"))
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return path


def _valid_relative(value: object) -> bool:
    if not isinstance(value, str) or not value or "\\" in value or "\0" in value:
        return False
    path = PurePosixPath(value)
    if path.is_absolute() or re.match(r"^[A-Za-z]:", value):
        return False
    # ".." is allowed (inputs elsewhere in the repository); verify checks that
    # every path stays inside the project before reading anything.
    return all(part not in {"", "."} for part in value.split("/"))


def parse_receipt(data: object, source_label: str = "receipt") -> Receipt:
    def invalid(detail: str) -> TexMiniError:
        return TexMiniError(f"Error: Invalid receipt '{source_label}': {detail}.")

    if not isinstance(data, dict):
        raise invalid("expected a JSON object")
    if data.get("schema_version") != RECEIPT_SCHEMA_VERSION:
        raise invalid("unsupported schema_version")

    def string(name: str, *, optional: bool = False) -> str | None:
        value = data.get(name)
        if value is None and optional:
            return None
        if not isinstance(value, str) or not value:
            raise invalid(f"{name} must be a non-empty string")
        return value

    def digest(name: str, *, optional: bool = False) -> str | None:
        value = data.get(name)
        if value is None and optional:
            return None
        if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
            raise invalid(f"{name} must be 64 lowercase hexadecimal digits")
        return value

    document = string("document")
    if "/" in document or not _valid_relative(document):
        raise invalid("document must be a file name")
    pdf = string("pdf")
    if not _valid_relative(pdf):
        raise invalid("pdf must be a relative POSIX path")
    latexmkrc = string("latexmkrc", optional=True)
    if latexmkrc is not None and not _valid_relative(latexmkrc):
        raise invalid("latexmkrc must be a relative POSIX path")
    args = data.get("latexmk_args")
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise invalid("latexmk_args must be a list of strings")
    epoch = data.get("source_date_epoch")
    if not isinstance(epoch, str) or _EPOCH.fullmatch(epoch) is None:
        raise invalid("source_date_epoch must be a string of 1 to 12 decimal digits")
    shell_escape = data.get("shell_escape")
    if not isinstance(shell_escape, bool):
        raise invalid("shell_escape must be a boolean")
    packages = data.get("packages")
    if not isinstance(packages, dict) or not all(
        isinstance(name, str) and (rev is None or (isinstance(rev, int) and not isinstance(rev, bool)))
        for name, rev in packages.items()
    ):
        raise invalid("packages must map package names to revisions")
    inputs = data.get("inputs")
    if not isinstance(inputs, dict) or not inputs:
        raise invalid("inputs must be a non-empty object")
    for path, value in inputs.items():
        if not _valid_relative(path):
            raise invalid(f"input path {path!r} must be a relative POSIX path")
        if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
            raise invalid(f"input {path!r} must have a SHA-256 digest")
    container = data.get("container")
    if container is not None and (
        not isinstance(container, dict)
        or set(container) != {"image", "platform"}
        or not all(isinstance(value, str) and value for value in container.values())
    ):
        raise invalid("container must be null or an object with image and platform")
    host_leaks = data.get("host_leaks", [])
    if host_leaks != []:
        raise invalid("host_leaks must be empty (texMini never writes a receipt for a leaking build)")
    from .latexmk_policy import check_receipt_latexmk_args, receipt_jobname
    from .model import ENGINE_ARGS

    try:
        check_receipt_latexmk_args(args)
    except TexMiniError as error:
        raise invalid(str(error).removeprefix("Error: ").rstrip(".")) from error
    jobname = string("jobname")
    if args:
        expected_jobname = receipt_jobname(args[0])
        if jobname != expected_jobname:
            raise invalid("jobname must match -jobname or the document name")
    elif latexmkrc is None:
        if jobname != PurePosixPath(document).stem:
            raise invalid("jobname must match -jobname or the document name")
    elif receipt_jobname(f"-jobname={jobname}") is None:
        raise invalid("jobname must be a safe plain file name")
    engine = string("engine")
    if engine not in ENGINE_ARGS:
        raise invalid("engine must be pdflatex, lualatex, or xelatex")
    platform = string("platform")
    if platform not in PLATFORM_KEYS:
        raise invalid(f"platform must be one of {', '.join(sorted(PLATFORM_KEYS))}")
    if container is not None:
        from .container import parse_image_ref, parse_platform

        try:
            if not parse_image_ref(container["image"]).pinned:
                raise TexMiniError("Error: the container image must be pinned by digest")
            parse_platform(container["platform"])
        except TexMiniError as error:
            raise invalid("container " + str(error).removeprefix("Error: ").rstrip(".")) from error
        if not platform.startswith("linux"):
            raise invalid("a container receipt must record a Linux platform")
    names = sorted(inputs)
    for first, second in zip(names, names[1:]):
        if second.startswith(first + "/"):
            raise invalid(f"input {first!r} is both a file and a directory")
    return Receipt(
        texmini_version=string("texmini_version"),
        document=document,
        jobname=jobname,
        latexmk_args=tuple(args),
        latexmkrc=latexmkrc,
        engine=engine,
        shell_escape=shell_escape,
        snapshot_id=string("snapshot_id"),
        tlpdb_sha256=digest("tlpdb_sha256", optional=True),
        lock_sha256=digest("lock_sha256"),
        packages=tuple(sorted(packages.items())),
        source_date_epoch=epoch,
        platform=platform,
        container=tuple(sorted(container.items())) if container is not None else None,
        view_key=digest("view_key", optional=True),
        inputs=tuple(sorted(inputs.items())),
        pdf=pdf,
        pdf_sha256=digest("pdf_sha256"),
    )


def load_receipt(path: Path) -> Receipt:
    if not path.is_file():
        raise TexMiniError(
            f"Error: Receipt not found: {path}. Create it with "
            "`texmini --locked --reproducible --receipt <document.tex>`."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise TexMiniError(f"Error: Could not read receipt '{path}': {error}") from error
    return parse_receipt(data, source_label=os.fspath(path))


__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "Receipt",
    "build_receipt",
    "collect_project_inputs",
    "default_receipt_path",
    "load_receipt",
    "parse_receipt",
    "project_boundary",
    "read_recorded_files",
    "serialize_receipt",
    "sha256_file",
    "write_receipt",
]
