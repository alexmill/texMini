"""``texmini verify``: check a build receipt and reproduce its PDF byte for byte.

Verification never writes inside the project. Static checks (receipt, lock,
inputs, the PDF on disk) run first and stop at the first failing stage. The
rebuild copies exactly the recorded inputs, the lockfile, and the project
latexmkrc into a temporary directory with the same relative layout (pdfTeX
derives the PDF /ID from the output file name, so the layout must match) and
runs a ``--locked --reproducible`` build there with the receipt's
SOURCE_DATE_EPOCH. A receipt made in a container is rebuilt in that image.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Callable

from .model import FailureKind, TexMiniError
from .receipt import (
    Receipt,
    _within,
    default_receipt_path,
    load_receipt,
    project_boundary,
    sha256_file,
)

EXIT_VERIFIED = 0
EXIT_MISMATCH = 1
EXIT_USAGE = 2
EXIT_INCONCLUSIVE = 3

STATUS_EXIT = {
    "verified": EXIT_VERIFIED,
    "mismatch": EXIT_MISMATCH,
    "rebuild_failed": EXIT_MISMATCH,
    "platform_mismatch": EXIT_INCONCLUSIVE,
    "error": EXIT_USAGE,
}
CHECK_NAMES = (
    "receipt",
    "lock",
    "inputs",
    "pdf_on_disk",
    "rebuild",
    "host_leaks",
    "complete_pdf",
    "pdf_sha256",
)


@dataclass
class Check:
    name: str
    status: str = "skipped"  # pass | fail | skipped
    detail: str = ""


@dataclass
class Mismatch:
    kind: str
    path: str | None = None
    expected: object = None
    actual: object = None
    field: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "path": self.path,
            "field": self.field,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass
class VerifyResult:
    document: str
    receipt: str
    status: str = "verified"
    checks: dict[str, Check] = field(
        default_factory=lambda: {name: Check(name) for name in CHECK_NAMES}
    )
    mismatches: list[Mismatch] = field(default_factory=list)
    platform: dict[str, object] = field(default_factory=dict)
    message: str = ""
    rebuilt_pdf: str | None = None
    kept: str | None = None

    @property
    def exit_code(self) -> int:
        return STATUS_EXIT[self.status]

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "document": self.document,
            "receipt": self.receipt,
            "message": self.message,
            "checks": [
                {"name": check.name, "status": check.status, "detail": check.detail}
                for check in self.checks.values()
            ],
            "mismatches": [mismatch.to_dict() for mismatch in self.mismatches],
            "platform": self.platform,
            "rebuilt_pdf": self.rebuilt_pdf,
            "kept": self.kept,
        }


def to_json(result: VerifyResult) -> str:
    return json.dumps(result.to_dict(), indent=2, sort_keys=True)


def render_human(result: VerifyResult) -> list[str]:
    lines = [f"texmini verify {result.document} ({result.receipt})"]
    for check in result.checks.values():
        status = {"pass": "ok", "fail": "FAIL", "skipped": "skipped"}[check.status]
        detail = f"  {check.detail}" if check.detail else ""
        lines.append(f"  {check.name:<12} {status}{detail}")
    for mismatch in result.mismatches:
        subject = mismatch.path or ""
        if mismatch.field:
            subject = f"{subject} {mismatch.field}".strip()
        lines.append(f"    {mismatch.kind}: {subject}")
        lines.append(f"      receipt: {mismatch.expected}")
        lines.append(f"      now:     {mismatch.actual}")
    if result.kept:
        lines.append(f"Kept the rebuild in {result.kept}")
    lines.append(result.message)
    return lines


# ---------------------------------------------------------------------------


def _fail(result: VerifyResult, check: str, status: str, message: str, detail: str = "") -> VerifyResult:
    result.checks[check].status = "fail"
    if detail:
        result.checks[check].detail = detail
    result.status = status
    result.message = message
    return result


def _regenerate_hint(result: VerifyResult) -> str:
    return (
        "If the change is intended, rebuild with "
        f"`texmini --locked --reproducible --receipt {result.document}` and commit the "
        "new receipt (and PDF)."
    )


def _lock_mismatches(receipt: Receipt, lock_path: Path) -> list[Mismatch]:
    from .lockfile import load_lockfile

    try:
        lock = load_lockfile(lock_path)
    except TexMiniError:
        return []
    found: list[Mismatch] = []
    for name in ("snapshot_id", "tlpdb_sha256", "engine", "shell_escape"):
        if getattr(lock, name) != getattr(receipt, name):
            found.append(
                Mismatch("lock", "texmini.lock", getattr(receipt, name), getattr(lock, name), name)
            )
    expected = dict(receipt.packages)
    actual = {package.name: package.revision for package in lock.packages}
    for name in sorted(set(expected) | set(actual)):
        if expected.get(name, "absent") != actual.get(name, "absent"):
            found.append(
                Mismatch(
                    "lock",
                    "texmini.lock",
                    expected.get(name),
                    actual.get(name),
                    f"packages.{name}",
                )
            )
    container = receipt.container_map
    if (container or {}).get("image") != lock.container_image and container is not None:
        found.append(
            Mismatch("lock", "texmini.lock", container["image"], lock.container_image, "container_image")
        )
    return found


def _escaping_paths(receipt: Receipt, base: Path) -> list[str]:
    """Receipt paths that leave the project, lexically or through a symlink.

    Nothing is read or hashed here: a receipt is untrusted input, and a path
    that escapes the project must not turn verify into a hash oracle for host
    files.
    """
    boundary = os.fspath(project_boundary(base))
    real_boundary = os.path.realpath(boundary)
    names = [
        receipt.document,
        "texmini.lock",
        receipt.pdf,
        *dict(receipt.inputs),
        *([receipt.latexmkrc] if receipt.latexmkrc is not None else []),
    ]
    escaping = []
    for name in names:
        path = os.path.normpath(os.path.join(base, name))
        if not _within(path, boundary) or not _within(os.path.realpath(path), real_boundary):
            escaping.append(name)
    return escaping


# Receipt fields that a rebuild reproduces and therefore must match.
CROSS_CHECKED_FIELDS = (
    "document",
    "jobname",
    "latexmk_args",
    "latexmkrc",
    "engine",
    "shell_escape",
    "snapshot_id",
    "tlpdb_sha256",
    "lock_sha256",
    "packages",
    "source_date_epoch",
    "container",
    "pdf",
)


def _metadata_mismatches(receipt: Receipt, rebuilt: Receipt, same_platform: bool) -> list[Mismatch]:
    fields = list(CROSS_CHECKED_FIELDS)
    if same_platform:
        # Only a rebuild on the receipt's platform (or in its image) observes
        # the platform and the composed TeX tree; across platforms both differ
        # by construction while the PDF can still match.
        fields += ["platform", "view_key"]
    found = []
    for name in fields:
        expected, actual = getattr(receipt, name), getattr(rebuilt, name)
        if expected != actual:
            if isinstance(expected, tuple):
                expected = receipt.to_dict()[name]
                actual = rebuilt.to_dict()[name]
            found.append(Mismatch("metadata", None, expected, actual, name))
    return found


def _stage(receipt: Receipt, base: Path, destination: Path) -> tuple[Path, Path]:
    """Copy the recorded closure into ``destination``; return (cwd, document)."""
    relative = [*dict(receipt.inputs), receipt.document]
    absolute = [os.path.normpath(os.path.join(base, name)) for name in relative]
    anchor = os.path.commonpath([os.fspath(base), *(os.path.dirname(p) for p in absolute)])
    root = destination / "project"
    # Marks the staged tree as the project boundary (see receipt.project_boundary),
    # so inputs recorded as ../ paths stay inside it.
    (root / ".git").mkdir(parents=True)

    def staged(path: str) -> Path:
        return root.joinpath(*Path(os.path.relpath(path, anchor)).parts)

    for source in absolute:
        target = staged(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    staged_base = staged(os.fspath(base))
    staged_base.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(base / "texmini.lock", staged_base / "texmini.lock")
    document = staged_base / receipt.document
    cwd = staged_base
    if receipt.latexmkrc is not None:
        cwd = staged(os.path.normpath(os.path.join(base, receipt.latexmkrc))).parent
    return cwd, document


def _run_native(receipt, cwd, document, staged_receipt, *, offline, bundle, verbose, reporter):
    from .build import run_tinytex_backend

    previous = Path.cwd()
    tex = os.path.relpath(document, cwd)
    try:
        os.chdir(cwd)
        return run_tinytex_backend(
            receipt.engine,
            True,
            verbose,
            tex,
            [*receipt.latexmk_args, tex],
            monotonic(),
            reporter,
            locked=True,
            reproducible=True,
            offline=offline,
            bundle=bundle,
            receipt=staged_receipt,
            source_date_epoch=receipt.source_date_epoch,
        )
    finally:
        os.chdir(previous)


def container_verify_argv(
    receipt: Receipt,
    stage_root: Path,
    cwd: Path,
    document: Path,
    staged_receipt: Path,
    *,
    offline: bool,
    bundle: str | None,
    lock,
    detect_engine=None,
    staging=None,
) -> list[str]:
    """The engine argv that rebuilds a container receipt in its own image.

    ``staging`` (a ``container.StagingArea``) must outlive the run when the
    engine stages file mounts (Apple ``container`` with a bundle tarball).
    """
    from .container import (
        detect_container_engine,
        host_user_ids,
        plan_container_run,
        prepare_container_command,
        resolve_container_image,
        selinux_enforcing,
    )

    container = receipt.container_map or {}
    image, platform, _warnings = resolve_container_image(
        container.get("image"), container.get("platform"), lock, locked=True, lock_mode=False
    )
    tex = os.path.relpath(document, cwd)
    argv = [
        "--locked",
        "--reproducible",
        f"--receipt={os.path.relpath(staged_receipt, cwd)}",
        *(["--offline"] if offline and bundle is None else []),
        *(["--bundle", bundle] if bundle is not None else []),
        *receipt.latexmk_args,
        tex,
    ]
    plan = plan_container_run(
        argv,
        tex_file=tex,
        image=image,
        platform=platform,
        reproducible=True,
        offline=offline,
        bundle=bundle,
        cwd=cwd,
        source_date_epoch=lambda _path: receipt.source_date_epoch,
        run_git=lambda _directory: os.fspath(stage_root),
    )
    engine = (detect_engine or detect_container_engine)()
    return prepare_container_command(
        engine, plan, host_ids=host_user_ids(), selinux=selinux_enforcing(), staging=staging
    )


def _run_engine(argv: list[str]) -> int:
    """Run the container with its output on stderr (stdout may carry JSON).

    Signals are handled as for ``--container`` builds (``container.run_engine``).
    """
    from .container import run_engine

    try:
        stdout = sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        stdout = subprocess.DEVNULL
    return run_engine(argv, stdout=stdout)


def _display(path: Path) -> str:
    try:
        return os.fspath(path.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return os.fspath(path)


def verify_document(tex_file: str, **options) -> VerifyResult:
    """Verify ``tex_file`` against its receipt; never raises for bad input.

    Any TexMiniError or OSError (a malformed receipt that slips past parsing,
    a staging failure, an engine that cannot start) becomes status ``error``
    so ``--json`` callers always get one result object and exit code 2.
    """
    receipt_path = options.get("receipt_path")
    try:
        return _verify_document(tex_file, **options)
    except (TexMiniError, OSError) as error:
        message = str(error) if isinstance(error, TexMiniError) else f"Error: {error}"
        label = receipt_path or os.fspath(default_receipt_path(Path(tex_file)))
        result = VerifyResult(document=tex_file, receipt=label)
        result.status = "error"
        result.message = message
        return result


def _verify_document(
    tex_file: str,
    *,
    receipt_path: str | None = None,
    keep: bool = False,
    offline: bool = False,
    bundle: str | None = None,
    verbose: bool = False,
    reporter=None,
    platform_key: Callable[[], str] | None = None,
    run_native: Callable[..., object] | None = None,
    run_engine: Callable[[list[str]], int] | None = None,
    detect_engine=None,
) -> VerifyResult:
    from .reporting import Reporter, document_warnings, incomplete_document_warnings
    from .runtime import tinytex_platform_key

    reporter = reporter or Reporter(verbose)
    platform_key = platform_key or tinytex_platform_key
    run_native = run_native or _run_native
    run_engine = run_engine or _run_engine
    document = Path(tex_file)
    receipt_file = Path(receipt_path) if receipt_path else default_receipt_path(document)
    result = VerifyResult(document=tex_file, receipt=_display(receipt_file))

    # 1. receipt ----------------------------------------------------------------
    if not document.is_file():
        return _fail(result, "receipt", "error", f"Error: Document not found: {tex_file}")
    try:
        receipt = load_receipt(receipt_file)
    except TexMiniError as error:
        return _fail(result, "receipt", "error", str(error))
    if receipt.document != document.name:
        return _fail(
            result, "receipt", "error",
            f"Error: {receipt_file} is the receipt of {receipt.document}, not {document.name}.",
        )
    base = document.resolve().parent
    escaping = _escaping_paths(receipt, base)
    if escaping:
        return _fail(
            result, "receipt", "error",
            "Error: the receipt names paths outside the project "
            f"({', '.join(escaping)}); refusing to read them.",
        )
    current_platform = platform_key()
    result.platform = {
        "receipt": receipt.platform,
        "current": current_platform,
        "container": receipt.container_map,
    }
    result.checks["receipt"] = Check("receipt", "pass", f"schema {receipt.schema_version}")

    # 2. lock ---------------------------------------------------------------------
    lock_path = base / "texmini.lock"
    if not lock_path.is_file():
        result.mismatches.append(Mismatch("lock", "texmini.lock", receipt.lock_sha256, None))
        return _fail(result, "lock", "mismatch", "Not verified: texmini.lock is missing.")
    actual_lock = sha256_file(lock_path)
    if actual_lock != receipt.lock_sha256:
        details = _lock_mismatches(receipt, lock_path) or [
            Mismatch("lock", "texmini.lock", receipt.lock_sha256, actual_lock, "sha256")
        ]
        result.mismatches.extend(details)
        return _fail(
            result, "lock", "mismatch",
            "Not verified: texmini.lock changed since the receipt was written. "
            + _regenerate_hint(result),
        )
    result.checks["lock"] = Check("lock", "pass", "texmini.lock matches lock_sha256")

    # 3. inputs -------------------------------------------------------------------
    for name, expected in receipt.inputs:
        path = base / name
        if not path.is_file():
            result.mismatches.append(Mismatch("input_missing", name, expected, None))
            continue
        actual = sha256_file(path)
        if actual != expected:
            result.mismatches.append(Mismatch("input_changed", name, expected, actual))
    if result.mismatches:
        names = ", ".join(m.path for m in result.mismatches)
        return _fail(
            result, "inputs", "mismatch",
            f"Not verified: {len(result.mismatches)} input(s) differ from the receipt: "
            f"{names}. " + _regenerate_hint(result),
            f"{len(result.mismatches)} of {len(receipt.inputs)} differ",
        )
    result.checks["inputs"] = Check("inputs", "pass", f"{len(receipt.inputs)} files match")

    # 4. PDF on disk ----------------------------------------------------------------
    pdf_on_disk = base / receipt.pdf
    if pdf_on_disk.is_file():
        actual_pdf = sha256_file(pdf_on_disk)
        if actual_pdf != receipt.pdf_sha256:
            result.mismatches.append(
                Mismatch("pdf_on_disk", receipt.pdf, receipt.pdf_sha256, actual_pdf)
            )
            return _fail(
                result, "pdf_on_disk", "mismatch",
                f"Not verified: {receipt.pdf} is not the PDF the receipt describes. "
                + _regenerate_hint(result),
            )
        result.checks["pdf_on_disk"] = Check("pdf_on_disk", "pass", receipt.pdf)
    else:
        result.checks["pdf_on_disk"].detail = f"{receipt.pdf} not present"

    # 5. rebuild ------------------------------------------------------------------
    bundle_abs = os.fspath(Path(bundle).resolve()) if bundle is not None else None
    workdir = Path(tempfile.mkdtemp(prefix="texmini-verify-"))
    try:
        cwd, staged_document = _stage(receipt, base, workdir)
        staged_receipt = staged_document.parent / ".texmini-verify.receipt.json"
        reporter.status(f"Rebuilding {receipt.document} from {len(receipt.inputs)} recorded inputs...")
        if receipt.container is not None:
            rebuilt = _rebuild_in_container(
                result, receipt, workdir / "project", cwd, staged_document, staged_receipt,
                offline=offline, bundle=bundle_abs, lock_path=lock_path,
                run_engine=run_engine, detect_engine=detect_engine,
            )
            if rebuilt is None:
                return result
        else:
            outcome = run_native(
                receipt, cwd, staged_document, staged_receipt,
                offline=offline, bundle=bundle_abs, verbose=verbose, reporter=reporter,
            )
            if outcome.returncode != 0:
                kind = outcome.failure_kind.value if outcome.failure_kind else "unknown"
                error = outcome.primary_error.message if outcome.primary_error else ""
                if outcome.host_leaks:
                    result.checks["rebuild"].status = "pass"
                    return _fail(
                        result, "host_leaks", "rebuild_failed",
                        "Not verified: the rebuild loaded host files outside the managed "
                        "runtime: " + "; ".join(outcome.host_leaks),
                    )
                return _fail(
                    result, "rebuild", "rebuild_failed",
                    f"Not verified: the rebuild failed ({kind}). {error}".rstrip(),
                    kind,
                )
            result.checks["rebuild"] = Check("rebuild", "pass", f"engine {receipt.engine}")
            result.checks["host_leaks"] = Check("host_leaks", "pass", "none")
            layout = outcome.layout
            if layout is not None:
                incomplete = incomplete_document_warnings(document_warnings(layout.log_path))
                if incomplete:
                    return _fail(
                        result, "complete_pdf", "rebuild_failed",
                        "Not verified: the rebuilt PDF has missing characters or "
                        "unresolved citations or references.",
                        f"{len(incomplete)} warnings",
                    )
            rebuilt = outcome.receipt
            if rebuilt is None:
                return _fail(
                    result, "complete_pdf", "rebuild_failed",
                    "Not verified: the rebuild produced no receipt.",
                )
        result.checks["complete_pdf"] = Check("complete_pdf", "pass", "no missing content")
        if keep:
            result.rebuilt_pdf = os.fspath(staged_document.parent / rebuilt.pdf)
        return _compare(result, receipt, rebuilt, current_platform)
    finally:
        if keep:
            result.kept = os.fspath(workdir)
        else:
            shutil.rmtree(workdir, ignore_errors=True)


def _rebuild_in_container(
    result, receipt, stage_root, cwd, document, staged_receipt, *, offline, bundle,
    lock_path, run_engine, detect_engine,
):
    from .container import StagingArea

    with StagingArea() as staging:
        return _rebuild_in_container_staged(
            result, receipt, stage_root, cwd, document, staged_receipt, offline=offline,
            bundle=bundle, lock_path=lock_path, run_engine=run_engine,
            detect_engine=detect_engine, staging=staging,
        )


def _rebuild_in_container_staged(
    result, receipt, stage_root, cwd, document, staged_receipt, *, offline, bundle,
    lock_path, run_engine, detect_engine, staging,
):
    from .container import EXIT_CONTAINER_PLATFORM, ContainerError
    from .lockfile import load_lockfile

    image = (receipt.container_map or {}).get("image")
    try:
        argv = container_verify_argv(
            receipt, stage_root, cwd, document, staged_receipt,
            offline=offline, bundle=bundle, lock=load_lockfile(lock_path),
            detect_engine=detect_engine, staging=staging,
        )
    except ContainerError as error:
        if error.kind == FailureKind.CONTAINER_UNAVAILABLE:
            _fail(
                result, "rebuild", "platform_mismatch",
                f"Inconclusive: the receipt was produced in container {image}, and no "
                f"container engine is available to rebuild in it here. {error}",
                "container unavailable",
            )
        else:
            _fail(result, "rebuild", "mismatch", f"Not verified: {error}")
        return None
    except TexMiniError as error:
        _fail(result, "rebuild", "rebuild_failed", f"Not verified: {error}")
        return None
    returncode = run_engine(argv)
    if returncode == EXIT_CONTAINER_PLATFORM:
        # A failed rebuild, never inconclusive: an older image or anything else
        # can also exit 78, and the host cannot tell them apart.
        _fail(
            result, "rebuild", "rebuild_failed",
            f"Not verified: the rebuild in container {image} failed with exit "
            f"{EXIT_CONTAINER_PLATFORM}, the status texMini's in-image platform check uses "
            f"when the container does not run {(receipt.container_map or {}).get('platform')}, "
            "the platform the receipt records (see the message above). Use an engine that "
            "honours --platform.",
            f"exit {EXIT_CONTAINER_PLATFORM} (platform refusal status)",
        )
        return None
    if returncode != 0 or not staged_receipt.is_file():
        _fail(
            result, "rebuild", "rebuild_failed",
            f"Not verified: the rebuild in container {image} failed (exit {returncode}). "
            "The image's texMini must support --receipt.",
            f"exit {returncode}",
        )
        return None
    result.checks["rebuild"] = Check("rebuild", "pass", f"container {image}")
    result.checks["host_leaks"] = Check("host_leaks", "pass", "none")
    return load_receipt(staged_receipt)


def _compare(result: VerifyResult, receipt: Receipt, rebuilt: Receipt, current_platform: str) -> VerifyResult:
    same_platform = receipt.container is not None or receipt.platform == current_platform
    result.platform["platform_checked"] = same_platform
    pdf_matched = rebuilt.pdf_sha256 == receipt.pdf_sha256
    metadata = _metadata_mismatches(receipt, rebuilt, same_platform)
    if metadata:
        result.checks["pdf_sha256"] = Check(
            "pdf_sha256",
            "pass" if pdf_matched else "fail",
            receipt.pdf_sha256 if pdf_matched else f"{rebuilt.pdf_sha256} != {receipt.pdf_sha256}",
        )
        result.mismatches.extend(metadata)
        pdf_note = (
            " (rebuilt PDF bytes matched the receipt's pdf_sha256)"
            if pdf_matched
            else " (rebuilt PDF bytes also differed)"
        )
        return _fail(
            result, "receipt", "mismatch",
            "Not verified: the rebuild does not reproduce the receipt's "
            + ", ".join(m.field for m in metadata)
            + pdf_note
            + ". The receipt was edited or written by a different setup. "
            + _regenerate_hint(result),
        )
    expected, actual = receipt.input_map, rebuilt.input_map
    for name in sorted(set(expected) | set(actual)):
        if name not in actual:
            result.mismatches.append(Mismatch("input_missing", name, expected[name], None))
        elif name not in expected:
            result.mismatches.append(Mismatch("input_new", name, None, actual[name]))
    if result.mismatches:
        result.checks["inputs"].status = "fail"
        return _fail(
            result, "rebuild", "mismatch",
            "Not verified: the rebuild read a different set of project files than the "
            "receipt records. " + _regenerate_hint(result),
        )
    if rebuilt.pdf_sha256 == receipt.pdf_sha256:
        result.checks["pdf_sha256"] = Check("pdf_sha256", "pass", receipt.pdf_sha256)
        result.status = "verified"
        result.message = (
            f"Verified: {receipt.pdf} reproduced byte for byte "
            f"(sha256 {receipt.pdf_sha256})."
        )
        if not same_platform:
            result.message += (
                f" Rebuilt on {current_platform}; the receipt's platform "
                f"({receipt.platform}) was not itself checked."
            )
        return result
    result.mismatches.append(Mismatch("pdf", receipt.pdf, receipt.pdf_sha256, rebuilt.pdf_sha256))
    if receipt.container is None and receipt.platform != current_platform:
        return _fail(
            result, "pdf_sha256", "platform_mismatch",
            f"Inconclusive: the rebuilt PDF differs, but the receipt was produced on "
            f"{receipt.platform} ({receipt.engine}) and this machine is {current_platform}. "
            "Byte identity across platforms is not guaranteed. Verify on "
            f"{receipt.platform}, or regenerate the receipt with --container for a "
            "platform-independent build.",
        )
    hints = []
    if rebuilt.texmini_version != receipt.texmini_version:
        hints.append(
            f"the receipt was written by texMini {receipt.texmini_version}, this is "
            f"{rebuilt.texmini_version}"
        )
    if rebuilt.view_key != receipt.view_key:
        hints.append("the composed TeX tree (view_key) differs")
    return _fail(
        result, "pdf_sha256", "mismatch",
        "Not verified: the rebuilt PDF differs from the receipt"
        + (f" ({'; '.join(hints)})" if hints else "")
        + ". Rerun with --keep to inspect the rebuilt PDF.",
    )


__all__ = [
    "EXIT_INCONCLUSIVE",
    "EXIT_MISMATCH",
    "EXIT_USAGE",
    "EXIT_VERIFIED",
    "VerifyResult",
    "container_verify_argv",
    "render_human",
    "to_json",
    "verify_document",
]
