import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path


ENGINE_ARGS = {
    "pdflatex": ["-pdf"],
    "lualatex": ["-lualatex"],
    "xelatex": ["-xelatex"],
}
MAX_INSTALL_ROUNDS = 20


class FailureKind(str, Enum):
    CEILING = "ceiling"
    CONTAINER_PLATFORM = "container_platform"
    CONTAINER_UNAVAILABLE = "container_unavailable"
    DISABLED = "disabled"
    DOWNLOAD_FAILED = "download_failed"
    HERMETIC_VIOLATION = "hermetic_violation"
    INCOMPLETE_PDF = "incomplete_pdf"
    INSTALL_FAILED = "install_failed"
    INTEGRITY = "integrity"
    INVALID_ARGUMENTS = "invalid_arguments"
    LOCK_DRIFT = "lock_drift"
    MISSING_PROJECT_FILE = "missing_project_file"
    ORDINARY = "ordinary"
    RUNTIME_ERROR = "runtime_error"
    UNIDENTIFIED = "unidentified"
    UNMAPPED = "unmapped"


class TexMiniError(Exception):
    def __init__(self, message: str = "", *, kind: FailureKind | None = None) -> None:
        super().__init__(message)
        self.kind = kind


class IntegrityError(TexMiniError):
    """A downloaded or bundled artifact does not match its pinned digest.

    The message names the exact artifact (file or bundle member)."""

    def __init__(self, message: str = "") -> None:
        super().__init__(message, kind=FailureKind.INTEGRITY)


class OfflineError(TexMiniError):
    """A download was attempted while texMini runs offline (--offline/--bundle)."""

    def __init__(self, message: str = "") -> None:
        super().__init__(message, kind=FailureKind.DISABLED)


class DownloadError(TexMiniError):
    """A network transport or HTTP failure occurred while fetching an artifact."""

    def __init__(self, message: str = "") -> None:
        super().__init__(message, kind=FailureKind.DOWNLOAD_FAILED)


class InvalidArgumentsError(TexMiniError):
    """The CLI invocation or option combination is invalid."""

    def __init__(self, message: str = "") -> None:
        super().__init__(message, kind=FailureKind.INVALID_ARGUMENTS)


class MissingProjectFileError(TexMiniError):
    """A required project input file (.tex, .bib, or bundle path) is missing."""

    def __init__(self, message: str = "") -> None:
        super().__init__(message, kind=FailureKind.MISSING_PROJECT_FILE)


@dataclass(frozen=True)
class PrimaryError:
    message: str
    file: str | None = None
    line: int | None = None


@dataclass(frozen=True)
class CliConfig:
    engine: str | None
    clean: bool
    verbose: bool
    auto_install: bool
    watch: bool
    shell_escape: bool
    latexmk_args: list[str]
    bib_files: list[str]
    tex_file: str | None
    lock: bool = False
    locked: bool = False
    reproducible: bool = False
    offline: bool = False
    bundle: str | None = None
    container: bool = False
    container_image: str | None = None
    container_platform: str | None = None
    # --receipt: "" selects the default path beside the document.
    receipt: str | None = None
    as_json: bool = False


@dataclass(frozen=True)
class BuildLayout:
    source: Path
    jobname: str
    aux_dir: Path
    out_dir: Path
    pdf_path: Path
    log_path: Path
    input_path_is_absolute: bool = False

    @classmethod
    def beside_source(cls, tex_file: str) -> "BuildLayout":
        source = Path(tex_file)
        base = source.with_suffix("")
        return cls(
            source,
            base.name,
            base.parent,
            base.parent,
            base.with_suffix(".pdf"),
            base.with_suffix(".log"),
            source.is_absolute(),
        )

    def _display_path(self, path: Path) -> str:
        if self.input_path_is_absolute:
            return os.fspath(path.resolve())
        try:
            return os.fspath(path.resolve().relative_to(Path.cwd().resolve()))
        except ValueError:
            return os.fspath(path)

    @property
    def display_pdf(self) -> str:
        return self._display_path(self.pdf_path)

    @property
    def display_log(self) -> str:
        return self._display_path(self.log_path)


@dataclass(frozen=True)
class SourceRequirements:
    files: tuple[str, ...]
    tools: tuple[str, ...]
    sources: tuple[Path, ...]
    uses_minted: bool = False


@dataclass(frozen=True)
class LockedPackage:
    name: str
    revision: int | None = None


@dataclass(frozen=True)
class ProjectLock:
    schema_version: int
    texmini_version: str
    snapshot_id: str
    repository: str
    tlpdb_sha256: str | None
    tlpdb_path: str
    engine: str
    shell_escape: bool
    packages: tuple[LockedPackage, ...]
    # Optional digest-pinned Linux image for --container builds (omitted when unset).
    container_image: str | None = None
    container_platform: str | None = None


@dataclass(frozen=True)
class BuildRequest:
    engine: str
    auto_install: bool
    tex_file: str
    latexmk_args: list[str]
    started_at: float
    lock: bool = False
    locked: bool = False
    reproducible: bool = False
    shell_escape: bool = False
    explicit_engine: str | None = None
    offline: bool = False
    bundle: Path | None = None
    # Write a build receipt here after a successful locked reproducible build.
    receipt: Path | None = None
    # Overrides SOURCE_DATE_EPOCH resolution (texmini verify replays a receipt's).
    source_date_epoch: str | None = None


@dataclass
class BuildOutcome:
    returncode: int
    elapsed_seconds: float
    pdf_changed: bool
    failure_kind: FailureKind | None = None
    missing_files: tuple[str, ...] = ()
    unmapped_files: tuple[str, ...] = ()
    project_files: tuple[str, ...] | None = None
    primary_error: PrimaryError | None = None
    layout: BuildLayout | None = None
    host_leaks: tuple[str, ...] = ()
    lockfile_written: Path | None = None
    runtime_view: str | None = None
    receipt: object | None = None  # texmini.receipt.Receipt
    receipt_written: Path | None = None

    def __post_init__(self) -> None:
        if isinstance(self.failure_kind, str):
            self.failure_kind = FailureKind(self.failure_kind)
