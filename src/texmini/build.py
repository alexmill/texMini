import os
import queue
import re
import secrets
import shutil
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic

from ._process import (
    deferred_signals,
    group_popen_kwargs,
    kill_process_tree,
    stop_process_tree,
)
from ._trace import span
from .fonts import detect_system_font_leaks, scalable_font_candidates
from .lockfile import (
    build_project_lock,
    check_container_lock,
    container_lock_fields,
    load_lockfile,
    lockfile_path,
    validate_runtime_for_lock,
    write_lockfile,
)
from .latexmk_policy import (
    engine_override_arguments,
    engine_selector_arguments,
    is_shell_escape_argument,
)
from .receipt import write_receipt
from .recovery import (
    DependencyEvidence, RecoveryPlan, authorize_recovery, MANAGED_FILE_EXTENSIONS,
)
from .model import (
    ENGINE_ARGS,
    IntegrityError,
    OfflineError,
    MAX_INSTALL_ROUNDS,
    BuildLayout,
    BuildOutcome,
    BuildRequest,
    CliConfig,
    FailureKind,
    PrimaryError,
    ProjectLock,
    TexMiniError,
)
from .project import (
    analyze_source_requirements,
    check_bibliography,
    babel_language_candidates,
    resolve_engine,
    tex_log_requirements,
    utf8_encoding_candidates,
)
from .reporting import (
    Reporter,
    document_warnings,
    format_elapsed,
    incomplete_document_warnings,
    primary_latex_error,
    report_failure,
    run_command,
    show_resolution_mappings,
)
from .view import (
    LockDriftError,
    RuntimeView,
    shell_escape_variables,
    ensure_state_dir_writable,
    ensure_view,
    load_baseline,
    reconstruct_baseline,
    resolve_locked_packages,
    runtime_state_dir,
    view_env,
)
from .runtime import (
    DIRECT_TOOL_PACKAGES,
    TINYTEX_ENGINE_PACKAGES,
    babel_resource_files,
    ensure_tinytex_engine,
    executable_on_path_with_env,
    effective_repository,
    install_tinytex_packages,
    install_tinytex_runtime,
    is_project_source_reference,
    load_runtime_manifest,
    managed_executable,
    missing_tinytex_source_files,
    read_runtime_metadata,
    resolve_snapshot_manifest,
    resolve_tinytex_packages,
    runtime_supports_layout_hook,
    tinytex_env,
    tinytex_platform_key,
    tinytex_root,
)

AUX_EXTENSIONS = [
    "acn",
    "acr",
    "alg",
    "aux",
    "bbl",
    "bcf",
    "bcf-SAVE-ERROR",
    "blg",
    "fls",
    "fdb_latexmk",
    "glg",
    "glo",
    "gls",
    "glsdefs",
    "idx",
    "ilg",
    "ind",
    "log",
    "nav",
    "nlg",
    "nlo",
    "nls",
    "out",
    "snm",
    "toc",
    "vrb",
    "run.xml",
    "synctex",
    "synctex.gz",
]
JOB_AUX_EXTENSIONS = [*AUX_EXTENSIONS, "xdy"]
FIXED_AUXILIARY_FILES = ["missfont.log"]
GENERATED_DIRECTORIES = ["_minted", "_minted-{jobname}"]
LAYOUT_HOOK_TIMEOUT_SECONDS = 60.0
# texMini exits 78 only from the in-image platform self-check
# (container.EXIT_CONTAINER_PLATFORM; not imported to keep builds light).
EXIT_RESERVED_PLATFORM = 78
DEFAULT_SOURCE_DATE_EPOCH = "0"
EPOCH_PATTERN = re.compile(r"[0-9]{1,12}")
# Under --locked without a shell-escape lock, texMini passes this last in the
# engine options (%O) so an earlier -shell-escape in an engine command cannot
# silently enable unrestricted \write18. It equals TeX Live's default policy.
RESTRICTED_SHELL_ESCAPE_ARG = "-latexoption=-shell-restricted"
LUATEX_TRAILER_ID_ENV = "TEXMINI_LUATEX_TRAILER_ID"


def resolve_source_date_epoch(source_path: Path) -> str:
    configured = os.environ.get("SOURCE_DATE_EPOCH")
    if configured is not None and configured.strip() != "":
        value = configured.strip()
        if EPOCH_PATTERN.fullmatch(value) is None:
            raise TexMiniError(
                "Error: SOURCE_DATE_EPOCH must be a non-negative integer Unix timestamp."
            )
        return value
    try:
        probe = subprocess.run(
            ["git", "log", "-1", "--format=%ct"],
            cwd=source_path.parent,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        probe = None
    if probe is not None and probe.returncode == 0:
        timestamp = probe.stdout.strip()
        if EPOCH_PATTERN.fullmatch(timestamp) is not None:
            return timestamp
    return DEFAULT_SOURCE_DATE_EPOCH


def engine_shell_escape_mode(log_path: Path) -> str | None:
    """The shell-escape mode the engine itself reports in its log header.

    Web2C engines print one fixed status line before the first ``**`` line:
    ``\\write18 enabled.`` / ``restricted \\write18 enabled.`` /
    ``\\write18 disabled.`` (pdfTeX, XeTeX) or ``system commands enabled.`` /
    ``restricted system commands enabled.`` (LuaTeX). It is the engine's own
    statement of how it ran, not a heuristic over document output.
    """
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as handle:
            header = []
            for line in handle:
                if line.startswith("**") or len(header) >= 20:
                    break
                header.append(line.strip())
    except OSError:
        return None
    for line in header:
        if line in {"\\write18 enabled.", "system commands enabled."}:
            return "unrestricted"
        if line in {"restricted \\write18 enabled.", "restricted system commands enabled."}:
            return "restricted"
        if line in {"\\write18 disabled.", "system commands disabled."}:
            return "disabled"
    return None


def luatex_trailer_id(source_date_epoch: str, document: str) -> str:
    """A path-independent PDF /ID for reproducible LuaLaTeX builds.

    LuaTeX derives its default trailer /ID from the absolute output path, so the
    same project built in two directories differs in /ID only. texMini's
    latexmkrc sets this value with LuaTeX's \\pdfvariable trailerid instead.
    """
    import hashlib

    digest = hashlib.md5(f"{source_date_epoch}\0{document}".encode("utf-8")).hexdigest()
    return digest.upper()


def apply_reproducible_env(
    env: dict[str, str], source_path: Path, source_date_epoch: str | None = None
) -> dict[str, str]:
    reproducible_env = env.copy()
    # kpathsea reads shell_escape (and its program-suffixed forms) from the
    # environment before texmf.cnf; a host setting must not enable \write18.
    # Explicit --shell-escape is passed to latexmk and is unaffected.
    for name in shell_escape_variables(reproducible_env):
        del reproducible_env[name]
    reproducible_env["SOURCE_DATE_EPOCH"] = (
        source_date_epoch
        if source_date_epoch is not None
        else resolve_source_date_epoch(source_path)
    )
    reproducible_env["FORCE_SOURCE_DATE"] = "1"
    reproducible_env["TZ"] = "UTC"
    return reproducible_env


@dataclass(frozen=True)
class CompileObservation:
    result: subprocess.CompletedProcess[str]
    layout: BuildLayout | None
    pdf_before: tuple[int, int] | None


def default_build_layout(tex_file: str) -> BuildLayout:
    return BuildLayout.beside_source(tex_file)


def _recorded_artifact_path(layout: BuildLayout, name: str) -> Path:
    path = Path(name)
    if not path.is_absolute():
        path = layout.source.parent / path
    return Path(os.path.abspath(os.fspath(path)))


def _recorded_build_files(layout: BuildLayout) -> tuple[set[Path], set[Path]]:
    inputs: set[Path] = set()
    outputs: set[Path] = set()
    fls_path = layout.aux_dir / f"{layout.jobname}.fls"
    if fls_path.is_file():
        for line in fls_path.read_text(encoding="utf-8", errors="replace").splitlines():
            kind, separator, name = line.partition(" ")
            if not separator or kind not in {"INPUT", "OUTPUT"}:
                continue
            destination = inputs if kind == "INPUT" else outputs
            destination.add(_recorded_artifact_path(layout, name))

    database_path = layout.aux_dir / f"{layout.jobname}.fdb_latexmk"
    if database_path.is_file():
        generated_section = False
        for line in database_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            stripped = line.strip()
            if stripped.startswith('["'):
                generated_section = False
                continue
            if stripped == "(generated)":
                generated_section = True
                continue
            if stripped.startswith("("):
                generated_section = False
                continue
            if generated_section:
                match = re.fullmatch(r'"([^"\n]+)"', stripped)
                if match:
                    outputs.add(_recorded_artifact_path(layout, match.group(1)))
                continue
            match = re.fullmatch(
                r'"([^"\n]+)"\s+\S+\s+\S+\s+\S+\s+"[^"\n]*"',
                stripped,
            )
            if match:
                inputs.add(_recorded_artifact_path(layout, match.group(1)))
    return inputs, outputs


def _is_auxiliary_artifact(path: Path) -> bool:
    return any(path.name.endswith(f".{extension}") for extension in AUX_EXTENSIONS)


def cleanup_auxiliary_files(tex_file: str, layout: BuildLayout | None = None) -> None:
    layout = layout or default_build_layout(tex_file)
    recorded_inputs, recorded_outputs = _recorded_build_files(layout)
    generated_artifacts = {
        path for path in recorded_outputs if _is_auxiliary_artifact(path)
    }
    project_inputs = recorded_inputs - recorded_outputs
    for path in generated_artifacts:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    for extension in JOB_AUX_EXTENSIONS:
        for directory in {layout.aux_dir, layout.out_dir}:
            path = Path(os.path.abspath(directory / f"{layout.jobname}.{extension}"))
            if path in project_inputs:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                pass
    for name in FIXED_AUXILIARY_FILES:
        path = Path(os.path.abspath(layout.source.parent / name))
        if path in project_inputs:
            continue
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    for pattern in GENERATED_DIRECTORIES:
        generated = Path(
            os.path.abspath(layout.aux_dir / pattern.format(jobname=layout.jobname))
        )
        if any(generated == path or generated in path.parents for path in project_inputs):
            continue
        if generated.is_dir():
            shutil.rmtree(generated)


def run_tinytex_compile(
    engine: str,
    latexmk_args: list[str] | tuple[str, ...],
    root: Path,
    force: bool = False,
    env: dict[str, str] | None = None,
    reporter: Reporter | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = tinytex_env(root) if env is None else env
    force_args = ["-g"] if force else []
    latexmk = executable_on_path_with_env("latexmk", env) or "latexmk"
    with span("latexmk_compile", engine=engine, forced=force):
        return run_command(
            [
                latexmk,
                *ENGINE_ARGS[engine],
                "-cd",
                "-interaction=nonstopmode",
                "-file-line-error",
                *force_args,
                *latexmk_args,
            ],
            reporter=reporter,
            env=env,
            cwd=cwd,
            check=False,
            process_group=True,
        )


def _layout_hook_code(nonce: str) -> tuple[str, str, str]:
    function_name = f"texmini_layout_{nonce}"
    marker = f"TEXMINI_LAYOUT_{nonce}|"
    acknowledgement = f"ACK_{nonce}\n"
    fields = ("aux_dir", "out_dir")
    encoded_fields = [
        *(f'unpack("H*",($x{{{field}}}//""))' for field in fields),
        'unpack("H*",($out2_dir//""))',
        *(
            f'unpack("H*",($x{{{field}}}//""))'
            for field in ("root_name", "log_file", "tex_file")
        ),
    ]
    encoded_output = ',"|",'.join(encoded_fields)
    code = (
        f"sub {function_name} {{ my %x=@_; "
        "my $old=select(STDOUT); $|=1; select($old); "
        f'print "{marker}",unpack("H*",good_cwd()),"|",'
        f'{encoded_output},"\\n"; '
        "my $ack=<STDIN>; "
        f'die "texmini layout acknowledgement failed\\n" unless '
        f'defined($ack) && $ack eq "{acknowledgement}"; '
        "return 0; } "
        f'add_hook("compile_begin","{function_name}");'
    )
    return code, marker, acknowledgement


def _decode_layout_field(value: str) -> str:
    return os.fsdecode(bytes.fromhex(value))


def _reported_path(compile_directory: Path, value: str) -> Path:
    path = Path(value) if value else Path(".")
    if not path.is_absolute():
        path = compile_directory / path
    return path.resolve()


def _layout_from_hook_fields(
    fields: list[str], tex_file: str
) -> BuildLayout:
    if len(fields) != 7:
        raise ValueError("unexpected latexmk layout field count")
    cwd_value, aux_value, out_value, out2_value, jobname, log_value, source_value = (
        _decode_layout_field(value) for value in fields
    )
    if not cwd_value or not jobname or not source_value:
        raise ValueError("latexmk omitted a required layout field")
    compile_directory = Path(cwd_value).resolve()
    aux_dir = _reported_path(compile_directory, aux_value)
    out_dir = _reported_path(compile_directory, out2_value or out_value)
    source = _reported_path(compile_directory, source_value)
    log_path = _reported_path(compile_directory, log_value)
    return BuildLayout(
        source,
        jobname,
        aux_dir,
        out_dir,
        out_dir / f"{jobname}.pdf",
        log_path,
        Path(tex_file).is_absolute(),
    )


def run_tinytex_compile_with_layout(
    engine: str,
    latexmk_args: list[str] | tuple[str, ...],
    tex_file: str,
    root: Path,
    env: dict[str, str] | None = None,
    reporter: Reporter | None = None,
    cwd: Path | None = None,
) -> CompileObservation:
    env = tinytex_env(root) if env is None else env
    reporter = reporter or Reporter()
    latexmk = executable_on_path_with_env("latexmk", env) or "latexmk"
    nonce = secrets.token_hex(12)
    hook_code, marker, acknowledgement = _layout_hook_code(nonce)
    args = [
        latexmk,
        *ENGINE_ARGS[engine],
        "-cd",
        "-interaction=nonstopmode",
        "-file-line-error",
        *latexmk_args,
        "-e",
        hook_code,
    ]
    options: dict[str, object] = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        # Own process group: an interrupt stops pdflatex & co., not only latexmk.
        # stdin is a pipe and TeX runs in nonstopmode, so nothing reads the TTY.
        **group_popen_kwargs(),
    }
    output_parts: list[str] = []
    layout: BuildLayout | None = None
    before: tuple[int, int] | None = None
    line_queue: queue.Queue[str | BaseException | None] = queue.Queue()

    with span("latexmk_compile", engine=engine, forced=False, layout_hook=True):
        with span(
            "subprocess", command=Path(args[0]).name, argument_count=len(args)
        ) as command_trace:
            process: subprocess.Popen[str] | None = None
            reader: threading.Thread | None = None

            def read_output() -> None:
                try:
                    for line in process.stdout:
                        line_queue.put(line)
                except BaseException as error:
                    line_queue.put(error)
                finally:
                    line_queue.put(None)

            deadline = monotonic() + LAYOUT_HOOK_TIMEOUT_SECONDS
            protocol_failed = False
            try:
                # A Ctrl-C/SIGTERM/SIGHUP while latexmk starts takes effect only
                # once it is known, so the except clause below can stop it.
                with deferred_signals():
                    process = subprocess.Popen(args, **options)
                    assert process.stdout is not None
                    assert process.stdin is not None
                    reader = threading.Thread(target=read_output, daemon=True)
                    reader.start()
                while True:
                    timeout = (
                        None
                        if layout is not None or protocol_failed
                        else max(0.0, deadline - monotonic())
                    )
                    try:
                        item = line_queue.get(timeout=timeout)
                    except queue.Empty:
                        protocol_failed = True
                        kill_process_tree(process)
                        continue
                    if item is None:
                        break
                    if isinstance(item, BaseException):
                        raise item
                    if item.startswith(marker):
                        try:
                            layout = _layout_from_hook_fields(
                                item.removeprefix(marker).rstrip("\r\n").split("|"),
                                tex_file,
                            )
                            before = pdf_snapshot(layout.pdf_path)
                            process.stdin.write(acknowledgement)
                            process.stdin.flush()
                            process.stdin.close()
                        except (BrokenPipeError, OSError, ValueError):
                            layout = None
                            before = None
                            protocol_failed = True
                            kill_process_tree(process)
                        continue
                    output_parts.append(item)
                    if reporter.verbose:
                        reporter.stream_output(item)
            except BaseException:
                # Ctrl-C, SIGTERM/SIGHUP (texmini._process.Terminated), or an
                # error: stop latexmk's whole process group. A surviving
                # pdflatex would keep the output pipe open and block the reader.
                if process is None:
                    raise
                stop_process_tree(process)
                if process.stdin is not None and not process.stdin.closed:
                    try:
                        process.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass
                if reader is not None:
                    reader.join(timeout=5)
                if process.stdout is not None and not (reader and reader.is_alive()):
                    process.stdout.close()
                raise
            if not process.stdin.closed:
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
            returncode = process.wait()
            reader.join()
            command_trace["returncode"] = returncode
            command_trace["layout_observed"] = layout is not None
            command_trace["protocol_failed"] = protocol_failed

    output = "".join(output_parts)
    reporter.observe_output(output)
    return CompileObservation(
        subprocess.CompletedProcess(args, returncode, output, None),
        layout,
        before,
    )


def resolve_build_layout(
    engine: str,
    latexmk_args: list[str] | tuple[str, ...],
    tex_file: str,
    env: dict[str, str],
    reporter: Reporter,
) -> BuildLayout:
    latexmk = executable_on_path_with_env("latexmk", env) or "latexmk"
    with span("latexmk_layout", engine=engine):
        result = run_command(
            [latexmk, *ENGINE_ARGS[engine], "-cd", "-dir-report-only", *latexmk_args],
            reporter=reporter,
            env=env,
            cwd=Path.cwd(),
            check=False,
        )
    if result.returncode != 0:
        raise TexMiniError(
            "Error: latexmk could not resolve the project configuration."
        )
    output = result.stdout or ""
    cwd_match = re.search(r"^Latexmk: Cwd: ['\"](.+?)['\"]$", output, re.MULTILINE)
    dirs_match = re.search(
        r"Normalized aux dir, out dir, out2 dir:\s*\n\s*['\"](.+?)['\"],\s*['\"](.+?)['\"],\s*['\"](.+?)['\"]",
        output,
    )
    job_match = re.search(
        r"Base name of generated files:\s*\n\s*['\"](.+?)['\"]", output
    )
    if not cwd_match or not dirs_match or not job_match:
        raise TexMiniError("Error: latexmk did not report the project output layout.")

    compile_directory = Path(cwd_match.group(1))
    aux_dir = Path(dirs_match.group(1))
    out_dir = Path(dirs_match.group(3))
    if not aux_dir.is_absolute():
        aux_dir = compile_directory / aux_dir
    if not out_dir.is_absolute():
        out_dir = compile_directory / out_dir
    jobname = job_match.group(1)
    source = Path(tex_file)
    input_path_is_absolute = source.is_absolute()
    if not source.is_absolute():
        source = Path.cwd() / source
    return BuildLayout(
        source.resolve(),
        jobname,
        aux_dir.resolve(),
        out_dir.resolve(),
        out_dir.resolve() / f"{jobname}.pdf",
        aux_dir.resolve() / f"{jobname}.log",
        input_path_is_absolute,
    )


def pdf_snapshot(path: Path) -> tuple[int, int] | None:
    if not path.is_file():
        return None
    stat_result = path.stat()
    return stat_result.st_mtime_ns, stat_result.st_size


def synctex_artifact_requested(
    latexmk_args: list[str] | tuple[str, ...], layout: BuildLayout
) -> bool:
    mode = _synctex_mode(latexmk_args)
    if not mode.strip("+-0"):
        return False
    suffix = "synctex" if mode.startswith("-") else "synctex.gz"
    artifacts = {
        layout.aux_dir / f"{layout.jobname}.{suffix}",
        layout.out_dir / f"{layout.jobname}.{suffix}",
    }
    return not any(artifact.is_file() for artifact in artifacts)


def _synctex_mode(latexmk_args: list[str] | tuple[str, ...]) -> str:
    for argument in reversed(latexmk_args):
        if match := re.match(r"^-+synctex(?:=(.*))?$", argument, re.IGNORECASE):
            return match.group(1) or "1"
    return "0"


def synctex_enabled(latexmk_args: list[str] | tuple[str, ...]) -> bool:
    return bool(_synctex_mode(latexmk_args).strip("+-0"))


def stale_failed_build(result: subprocess.CompletedProcess[str]) -> bool:
    if result.returncode == 0:
        return False
    output = (getattr(result, "stdout", "") or "").lower()
    return "nothing to do" in output or "up-to-date" in output


def resolve_layout_and_snapshot(
    request: BuildRequest, env: dict[str, str], reporter: Reporter
) -> tuple[BuildLayout, tuple[int, int] | None]:
    layout = resolve_build_layout(
        request.engine, request.latexmk_args, request.tex_file, env, reporter
    )
    return layout, pdf_snapshot(layout.pdf_path)


def _dependency_plan(
    root: Path, files: dict[str, tuple[str, str]], resolved: dict[str, str],
    project_owned: set[str], tools: list[str], *, auto_install: bool,
    attempted: set[str], reporter: Reporter,
) -> RecoveryPlan:
    evidence = [
        DependencyEvidence(
            name, "file", requirement, absence,
            "project" if (
                name in project_owned
                or Path(name.replace("\\", "/")).name in project_owned
            ) else "managed",
            (resolved[name],) if name in resolved else (), "texlive-file-index",
        )
        for name, (requirement, absence) in files.items()
    ]
    evidence.extend(
        DependencyEvidence(
            tool, "tool", "declared or runtime-requested build tool",
            "lookup" if managed_executable(root, tool) is None else None,
            "managed", (DIRECT_TOOL_PACKAGES[tool],) if tool in DIRECT_TOOL_PACKAGES else (),
            "supported-tool",
        )
        for tool in dict.fromkeys(tools)
    )
    plan = authorize_recovery(evidence, auto_install=auto_install, attempted=attempted)
    if reporter.verbose:
        for resource, reason in plan.rejected:
            reporter.status(f"Recovery not authorized for {resource}: {reason}.")
    return plan


def _local_runtime_names(tex_file: str, managed_root: Path) -> set[str]:
    source_directory = Path(tex_file).resolve().parent
    project_root = Path.cwd().resolve()
    if not source_directory.is_relative_to(project_root):
        project_root = source_directory
    local_names: set[str] = set()
    managed_root = managed_root.resolve()
    for directory, children, names in os.walk(project_root):
        if Path(directory).resolve().is_relative_to(managed_root):
            children[:] = []
            continue
        local_names.update(
            name for name in names
            if Path(name).suffix.lower() in MANAGED_FILE_EXTENSIONS
        )
    return local_names


def _project_root_for(tex_file: str) -> Path:
    source_directory = Path(tex_file).resolve().parent
    project_root = Path.cwd().resolve()
    try:
        source_directory.relative_to(project_root)
    except ValueError:
        return source_directory
    return project_root


def locked_latexmk_rc_args(cwd: Path) -> list[str]:
    """latexmk rc arguments for locked builds.

    ``-norc`` stops latexmk from reading the user's ~/.latexmkrc (or
    $XDG_CONFIG_HOME/latexmk/latexmkrc) and any system rc file. texMini's own
    rc file and the project's rc file are then read explicitly, in the same
    order latexmk uses automatically, so project configuration is preserved.
    """
    args = ["-norc", "-r", os.fspath(Path(__file__).with_name("texmini_latexmkrc"))]
    for name in (".latexmkrc", "latexmkrc"):
        candidate = cwd / name
        if candidate.is_file():
            args.extend(["-r", os.fspath(candidate)])
            break
    return args


def _prepare_locked_view(
    root: Path,
    lock: ProjectLock,
    request: BuildRequest,
    engine: str,
    manifest,
    reporter: Reporter,
    source=None,
) -> RuntimeView | BuildOutcome:
    """Compose the isolated TeX view for a locked build.

    The view contains exactly the pristine TinyTeX baseline plus the packages
    recorded in texmini.lock. Nothing here writes to the shared runtime.
    ``source`` is a verified archival bundle that replaces the repository.
    """
    # Populating the store from a bundle the user named is allowed even with
    # --no-install: the bundle is an explicit, verified, offline source.
    auto_install = request.auto_install or source is not None

    def disabled(message: str) -> BuildOutcome:
        env = tinytex_env(root)
        layout, pdf_before = resolve_layout_and_snapshot(request, env, reporter)
        return BuildOutcome(
            1,
            monotonic() - request.started_at,
            pdf_snapshot(layout.pdf_path) != pdf_before,
            failure_kind=FailureKind.DISABLED,
            primary_error=PrimaryError(message),
            layout=layout,
        )

    state_dir = runtime_state_dir(root)
    ensure_state_dir_writable(state_dir, root)
    metadata = read_runtime_metadata(root) or {}
    platform_key = str(metadata.get("platform") or tinytex_platform_key())
    baseline = load_baseline(root, state_dir, platform_key)
    if baseline is None:
        if not auto_install:
            return disabled(
                "The pristine TinyTeX baseline for locked builds is not recorded; "
                "rerun without --no-install to record it"
            )
        if source is not None:
            baseline = reconstruct_baseline(
                root, state_dir, platform_key, reporter, source=source, manifest=manifest
            )
        else:
            baseline = reconstruct_baseline(
                root, state_dir, platform_key, reporter, manifest=manifest
            )
    repository = source if source is not None else effective_repository(manifest, lock.repository)
    try:
        resolution = resolve_locked_packages(
            baseline,
            lock,
            state_dir,
            repository,
            auto_install=auto_install,
            reporter=reporter,
        )
    except LockDriftError as drift:
        layout, pdf_before = resolve_layout_and_snapshot(request, tinytex_env(root), reporter)
        return BuildOutcome(
            1,
            monotonic() - request.started_at,
            pdf_snapshot(layout.pdf_path) != pdf_before,
            failure_kind=FailureKind.LOCK_DRIFT,
            primary_error=PrimaryError(str(drift)),
            layout=layout,
        )
    if resolution.missing:
        return disabled(
            f"Locked packages are not installed: {', '.join(resolution.missing)}"
        )
    view = ensure_view(
        root,
        state_dir,
        baseline,
        resolution.entries,
        snapshot_id=lock.snapshot_id,
        engine=engine,
        reporter=reporter,
    )
    if reporter.verbose:
        reporter.status(
            f"Using isolated locked view {view.key[:12]} ({view.link_mode}) at {view.path}"
        )
    if managed_executable(view.path, engine) is None:
        engine_pkg = TINYTEX_ENGINE_PACKAGES.get(engine)
        locked_names = {pkg.name for pkg in lock.packages}
        if engine_pkg and engine_pkg not in locked_names:
            raise TexMiniError(
                f"Error: Engine '{engine}' is not installed and its package "
                f"'{engine_pkg}' is not recorded in texmini.lock. "
                f"Run `texmini --lock --engine {engine} {request.tex_file}` to update the lockfile."
            )
        raise TexMiniError(
            f"Error: Locked runtime does not provide the '{engine}' engine at {view.path}."
        )
    return view


@contextmanager
def offline_scope(enabled: bool):
    """Disable every texMini download for the duration of a build.

    The flag is an environment variable so that it also reaches the tlmgr
    download helper (``python -m texmini._download``) in subprocesses.
    """
    from ._download import OFFLINE_ENVIRONMENT_VARIABLE

    if not enabled:
        yield
        return
    previous = os.environ.get(OFFLINE_ENVIRONMENT_VARIABLE)
    os.environ[OFFLINE_ENVIRONMENT_VARIABLE] = "1"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(OFFLINE_ENVIRONMENT_VARIABLE, None)
        else:
            os.environ[OFFLINE_ENVIRONMENT_VARIABLE] = previous


def _early_outcome(
    request: BuildRequest, kind: FailureKind, error: TexMiniError
) -> BuildOutcome:
    message = str(error)
    if message.startswith("Error: "):
        message = message[len("Error: "):]
    return BuildOutcome(
        1,
        monotonic() - request.started_at,
        False,
        failure_kind=kind,
        primary_error=PrimaryError(message),
        layout=default_build_layout(request.tex_file),
    )


def _open_offline_source(
    request: BuildRequest, lock: ProjectLock, manifest, root: Path
):
    """Verify the archival bundle (if any) before anything is installed.

    Returns the bundle source, or None for --offline without a bundle. Fails
    before any state is created when no runtime is installed and none can be
    taken from the bundle.
    """
    source = None
    if request.bundle is not None:
        from .bundle import BundleSource, verify_bundle

        source = BundleSource.open(request.bundle)
        verify_bundle(source, lock, manifest)
    if not root.exists():
        platform_key = tinytex_platform_key()
        asset = manifest.assets.get(platform_key)
        if source is None or asset is None or not source.has_runtime_asset(asset.filename):
            hint = (
                "Re-create the bundle with `texmini bundle --include-runtime`"
                if source is not None
                else "Pass --bundle with a bundle made by `texmini bundle --include-runtime`"
            )
            raise OfflineError(
                f"Error: No TinyTeX runtime for snapshot '{lock.snapshot_id}' is installed "
                f"at {root}, and downloads are disabled (--offline/--bundle). {hint}, or "
                "install the runtime while online with `texmini install-tinytex`."
            )
    return source


def _run_build(request: BuildRequest, reporter: Reporter) -> BuildOutcome:
    views: list[RuntimeView] = []
    with offline_scope(request.offline or request.bundle is not None):
        outcome = _run_build_in_runtime(request, reporter, views)
    if views:
        outcome.runtime_view = views[0].key
    return outcome


def _run_build_in_runtime(
    request: BuildRequest, reporter: Reporter, views: list[RuntimeView]
) -> BuildOutcome:
    lock: ProjectLock | None = None
    default_manifest = load_runtime_manifest()
    manifest = default_manifest
    effective_shell_escape = request.shell_escape or any(
        is_shell_escape_argument(arg) for arg in request.latexmk_args
    )
    engine = request.engine

    if request.locked:
        lock = load_lockfile(lockfile_path(request.tex_file))
        manifest = resolve_snapshot_manifest(lock.snapshot_id, default_manifest) or default_manifest
        check_container_lock(lock)
        if (
            request.explicit_engine is not None
            and request.explicit_engine != lock.engine
        ):
            raise TexMiniError(
                f"Error: --engine {request.explicit_engine} conflicts with "
                f"texmini.lock engine '{lock.engine}'."
            )
        engine = lock.engine
        selectors = engine_selector_arguments(request.latexmk_args)
        if selectors:
            raise TexMiniError(
                f"Error: --locked builds with the engine in texmini.lock ({lock.engine}); "
                f"remove the latexmk engine option(s) {', '.join(selectors)}."
            )
        overrides = engine_override_arguments(request.latexmk_args)
        if overrides and not lock.shell_escape:
            raise TexMiniError(
                "Error: --locked rejects latexmk arguments that replace or extend the "
                f"TeX engine command ({', '.join(overrides)}): they can enable shell "
                "escape that texmini.lock (shell_escape: false) does not permit. Put "
                "build settings in the project latexmkrc, or re-lock with "
                "`texmini --lock --shell-escape` if the document needs them."
            )
        if effective_shell_escape and not lock.shell_escape:
            raise TexMiniError(
                "Error: --shell-escape is not permitted by texmini.lock "
                "(shell_escape is false). Re-lock with `texmini --lock --shell-escape` "
                "if external command execution is required."
            )
        root = tinytex_root(lock.snapshot_id)
        validate_runtime_for_lock(root, lock, manifest)
    else:
        root = tinytex_root()

    host_leaks: list[str] = []
    if request.reproducible and effective_shell_escape:
        host_leaks.append(
            "--shell-escape permits arbitrary external commands outside the managed TeX runtime"
        )
        if request.locked:
            layout = default_build_layout(request.tex_file)
            return BuildOutcome(
                1,
                monotonic() - request.started_at,
                False,
                failure_kind=FailureKind.HERMETIC_VIOLATION,
                primary_error=PrimaryError(
                    "Hermetic locked build rejected: --shell-escape is disallowed "
                    "with --reproducible --locked"
                ),
                layout=layout,
                host_leaks=tuple(host_leaks),
            )

    source = None
    if lock is not None and (request.offline or request.bundle is not None):
        try:
            source = _open_offline_source(request, lock, manifest, root)
        except IntegrityError as error:
            return _early_outcome(request, FailureKind.INTEGRITY, error)
        except OfflineError as error:
            return _early_outcome(request, FailureKind.DISABLED, error)
    try:
        try:
            if source is not None:
                install_tinytex_runtime(root, reporter, source=source, manifest=manifest)
            elif manifest is not default_manifest:
                install_tinytex_runtime(root, reporter, manifest=manifest)
            else:
                install_tinytex_runtime(root, reporter)
        except IntegrityError as error:
            if lock is None:
                raise
            return _early_outcome(request, FailureKind.INTEGRITY, error)
        except OfflineError as error:
            if lock is None:
                raise
            return _early_outcome(request, FailureKind.DISABLED, error)
        extra_managed_roots: tuple[Path, ...] = ()
        if lock is not None:
            locked_request = BuildRequest(
                engine,
                request.auto_install,
                request.tex_file,
                request.latexmk_args,
                request.started_at,
                lock=request.lock,
                locked=request.locked,
                reproducible=request.reproducible,
                shell_escape=effective_shell_escape,
                explicit_engine=request.explicit_engine,
            )
            try:
                prepared = _prepare_locked_view(
                    root, lock, locked_request, engine, manifest, reporter, source=source
                )
            except IntegrityError as error:
                return _early_outcome(request, FailureKind.INTEGRITY, error)
            except OfflineError as error:
                return _early_outcome(request, FailureKind.DISABLED, error)
            if isinstance(prepared, BuildOutcome):
                return prepared
            views.append(prepared)
            # From here on the locked build sees only its isolated view.
            root = prepared.path
            extra_managed_roots = prepared.source_roots
            env = view_env(root)
        else:
            env = tinytex_env(root)
    finally:
        if source is not None:
            source.close()
    if request.reproducible:
        ignored = shell_escape_variables(os.environ)
        if ignored:
            reporter.warning(
                "Warning: Ignored shell-escape settings inherited from the environment "
                f"under --reproducible: {', '.join(ignored)}"
            )
        env = apply_reproducible_env(
            env, Path(request.tex_file).resolve(), request.source_date_epoch
        )
        if engine == "lualatex":
            env[LUATEX_TRAILER_ID_ENV] = luatex_trailer_id(
                env["SOURCE_DATE_EPOCH"], Path(request.tex_file).name
            )

    if lock is None and request.auto_install:
        ensure_tinytex_engine(root, engine, env, reporter)
    elif lock is None and managed_executable(root, engine) is None:
        layout, pdf_before = resolve_layout_and_snapshot(request, env, reporter)
        return BuildOutcome(
            1,
            monotonic() - request.started_at,
            pdf_snapshot(layout.pdf_path) != pdf_before,
            failure_kind=FailureKind.DISABLED,
            primary_error=PrimaryError(
                f"{engine} is not installed in TinyTeX; "
                "rerun without --no-install to install it"
            ),
            layout=layout,
        )

    latexmk_args = list(request.latexmk_args)
    if lock is not None:
        restricted = [] if effective_shell_escape else [RESTRICTED_SHELL_ESCAPE_ARG]
        latexmk_args = [*locked_latexmk_rc_args(Path.cwd()), *restricted, *latexmk_args]
    effective_request = BuildRequest(
        engine,
        request.auto_install,
        request.tex_file,
        latexmk_args,
        request.started_at,
        lock=request.lock,
        locked=request.locked,
        reproducible=request.reproducible,
        shell_escape=effective_shell_escape,
        explicit_engine=request.explicit_engine,
    )
    requirements = analyze_source_requirements(effective_request.tex_file)
    source_files = list(requirements.files)
    project_owned_files = {
        file_name
        for file_name in source_files
        if is_project_source_reference(file_name)
    } | {
        path.name
        for path in requirements.sources
        if path.suffix.lower() in {".sty", ".cls", ".bst", ".bbx", ".cbx", ".fd", ".ldf"}
    }
    project_owned_files.update(_local_runtime_names(effective_request.tex_file, root))
    if (
        "repstopdf" in requirements.tools
        and executable_on_path_with_env("gs", env) is None
    ):
        layout, pdf_before = resolve_layout_and_snapshot(
            effective_request, env, reporter
        )
        return BuildOutcome(
            1,
            monotonic() - effective_request.started_at,
            pdf_snapshot(layout.pdf_path) != pdf_before,
            failure_kind=FailureKind.ORDINARY,
            primary_error=PrimaryError(
                "EPS conversion requires Ghostscript (gs); install Ghostscript "
                "with your operating system's package manager and retry"
            ),
            layout=layout,
        )
    if requirements.uses_minted and "-shell-escape" not in effective_request.latexmk_args:
        layout, pdf_before = resolve_layout_and_snapshot(
            effective_request, env, reporter
        )
        return BuildOutcome(
            1,
            monotonic() - effective_request.started_at,
            pdf_snapshot(layout.pdf_path) != pdf_before,
            failure_kind=FailureKind.ORDINARY,
            primary_error=PrimaryError(
                "minted requires external code execution; rerun with --shell-escape"
            ),
            layout=layout,
        )
    missing_tools = [
        tool
        for tool in requirements.tools
        if managed_executable(root, tool) is None
    ]
    attempted_packages: set[str] = set()
    install_rounds = 0

    if effective_request.locked and missing_tools:
        layout, pdf_before = resolve_layout_and_snapshot(
            effective_request, env, reporter
        )
        tool = missing_tools[0]
        return BuildOutcome(
            1,
            monotonic() - effective_request.started_at,
            pdf_snapshot(layout.pdf_path) != pdf_before,
            failure_kind=FailureKind.LOCK_DRIFT,
            primary_error=PrimaryError(
                f"{tool} is required by the document but is not in texmini.lock"
            ),
            layout=layout,
        )

    if not effective_request.auto_install and missing_tools:
        layout, pdf_before = resolve_layout_and_snapshot(
            effective_request, env, reporter
        )
        tool = missing_tools[0]
        return BuildOutcome(
            1,
            monotonic() - effective_request.started_at,
            pdf_snapshot(layout.pdf_path) != pdf_before,
            failure_kind=FailureKind.DISABLED,
            primary_error=PrimaryError(f"{tool} is required but not installed"),
            layout=layout,
        )

    if effective_request.auto_install and not effective_request.locked:
        source_missing = missing_tinytex_source_files(
            root,
            effective_request.tex_file,
            env,
            source_files,
            source_paths=requirements.sources,
            project_scan_complete=True,
            reporter=reporter,
        )
        if source_missing or missing_tools:
            reporter.status(f"Analyzing {effective_request.tex_file}...")
        source_resolved = (
            resolve_tinytex_packages(root, source_missing, env=env, reporter=reporter)
            if source_missing
            else {}
        )
        initial_plan = _dependency_plan(
            root, {name: ("source declaration", "lookup") for name in source_missing},
            source_resolved, project_owned_files, list(requirements.tools),
            auto_install=effective_request.auto_install, attempted=attempted_packages, reporter=reporter,
        )
        initial_packages = list(initial_plan.packages)
        show_resolution_mappings(source_resolved, reporter)
        if initial_packages:
            noun = "package" if len(initial_packages) == 1 else "packages"
            reporter.status(
                f"Installing {len(initial_packages)} {noun}: {', '.join(initial_packages)}"
            )
            install_result = install_tinytex_packages(
                root, initial_packages, env, reporter
            )
            attempted_packages.update(initial_packages)
            install_rounds += 1
            if install_result.returncode != 0:
                layout, pdf_before = resolve_layout_and_snapshot(
                    effective_request, env, reporter
                )
                return BuildOutcome(
                    install_result.returncode,
                    monotonic() - effective_request.started_at,
                    pdf_snapshot(layout.pdf_path) != pdf_before,
                    failure_kind=FailureKind.INSTALL_FAILED,
                    layout=layout,
                )
            unavailable_tools = [
                tool
                for tool in missing_tools
                if managed_executable(root, tool) is None
            ]
            if unavailable_tools:
                raise TexMiniError(
                    "Error: TinyTeX package installation completed but did not "
                    f"provide: {', '.join(unavailable_tools)}."
                )

    reporter.status(f"Compiling {effective_request.tex_file}...")
    force_compile = effective_request.reproducible
    if (
        not force_compile
        and not effective_request.lock
        and runtime_supports_layout_hook(root)
        and not synctex_enabled(effective_request.latexmk_args)
    ):
        observation = run_tinytex_compile_with_layout(
            effective_request.engine,
            effective_request.latexmk_args,
            effective_request.tex_file,
            root,
            env=env,
            reporter=reporter,
            cwd=Path.cwd(),
        )
        if observation.layout is not None:
            result = observation.result
            layout = observation.layout
            pdf_before = observation.pdf_before
        else:
            layout, pdf_before = resolve_layout_and_snapshot(
                effective_request, env, reporter
            )
            result = run_tinytex_compile(
                effective_request.engine,
                effective_request.latexmk_args,
                root,
                env=env,
                reporter=reporter,
                cwd=Path.cwd(),
            )
    else:
        layout, pdf_before = resolve_layout_and_snapshot(
            effective_request, env, reporter
        )
        # --lock records packages from the recorder output of this very run.
        # An existing .fls may come from an earlier build in a different tree
        # (for example an isolated --locked view), so always recompile.
        needs_fls = effective_request.lock
        result = run_tinytex_compile(
            effective_request.engine,
            effective_request.latexmk_args,
            root,
            force=force_compile
            or needs_fls
            or synctex_artifact_requested(effective_request.latexmk_args, layout),
            env=env,
            reporter=reporter,
            cwd=Path.cwd(),
        )
    if stale_failed_build(result):
        reporter.status(
            "Previous failed build state found; rerunning TeX for fresh diagnostics."
        )
        result = run_tinytex_compile(
            effective_request.engine,
            effective_request.latexmk_args,
            root,
            force=True,
            env=env,
            reporter=reporter,
            cwd=Path.cwd(),
        )
    last_missing_files: list[str] = []
    last_unmapped_files: list[str] = []

    while result.returncode != 0:
        missing_files, log_tools = tex_log_requirements(layout.log_path)
        file_evidence = {
            name: ("TeX missing-file diagnostic", "diagnostic") for name in missing_files
        }
        if effective_request.engine == "pdflatex":
            font_candidates = scalable_font_candidates(
                root, layout.log_path,
                layout.aux_dir / f"{layout.jobname}.fls", requirements.sources,
            )
            if font_candidates:
                for file_name in missing_tinytex_source_files(
                    root, effective_request.tex_file, source_files=font_candidates,
                    env=env, source_paths=requirements.sources, reporter=reporter,
                ):
                    file_evidence[file_name] = (
                        "recorded metric and upstream outline mapping", "lookup",
                    )
                    if file_name not in missing_files:
                        missing_files.append(file_name)
        candidates = babel_language_candidates(layout.log_path)
        if candidates:
            candidates = babel_resource_files(
                root, effective_request.tex_file, candidates, env=env, reporter=reporter,
            )
            for file_name in missing_tinytex_source_files(
                root, effective_request.tex_file, source_files=candidates,
                env=env, source_paths=requirements.sources, reporter=reporter,
            ):
                file_evidence[file_name] = (
                    "Babel runtime request and language definition", "lookup",
                )
                if file_name not in missing_files:
                    missing_files.append(file_name)
        dfu_candidates = utf8_encoding_candidates(layout.log_path)
        if dfu_candidates:
            for file_name in missing_tinytex_source_files(
                root, effective_request.tex_file, source_files=dfu_candidates,
                env=env, source_paths=requirements.sources, reporter=reporter,
            ):
                file_evidence[file_name] = (
                    "LaTeX UTF-8 font encoding mapping", "lookup",
                )
                if file_name not in missing_files:
                    missing_files.append(file_name)
        for missing_file in missing_tinytex_source_files(
            root,
            effective_request.tex_file,
            env,
            source_files,
            source_paths=requirements.sources,
            project_scan_complete=True,
            reporter=reporter,
        ):
            file_evidence[missing_file] = ("source declaration", "lookup")
            if missing_file not in missing_files:
                missing_files.append(missing_file)
        requested_tools = [*log_tools, *requirements.tools]
        last_missing_files = missing_files

        if effective_request.locked:
            unlocked_files = [
                file_name
                for file_name in missing_files
                if file_name not in project_owned_files
            ]
            unlocked_tools = [
                tool
                for tool in requested_tools
                if managed_executable(root, tool) is None
            ]
            failure_kind = (
                FailureKind.LOCK_DRIFT
                if unlocked_files or unlocked_tools
                else FailureKind.ORDINARY
            )
            break

        if not effective_request.auto_install:
            failure_kind = (
                FailureKind.DISABLED
                if missing_files or any(
                    managed_executable(root, tool) is None for tool in requested_tools
                )
                else FailureKind.ORDINARY
            )
            break

        resolvable_missing_files = [
            file_name
            for file_name in missing_files
            if file_name not in project_owned_files
        ]
        resolved = (
            resolve_tinytex_packages(
                root, resolvable_missing_files, env=env, reporter=reporter
            )
            if resolvable_missing_files
            else {}
        )
        show_resolution_mappings(resolved, reporter)
        last_unmapped_files = [
            file_name for file_name in missing_files if file_name not in resolved
        ]
        plan = _dependency_plan(
            root, file_evidence, resolved, project_owned_files, requested_tools,
            auto_install=effective_request.auto_install, attempted=attempted_packages, reporter=reporter,
        )
        packages = list(plan.packages)
        if not packages:
            if last_unmapped_files:
                failure_kind = FailureKind.UNMAPPED
            elif primary_latex_error(layout.log_path, effective_request.tex_file, missing_files):
                failure_kind = FailureKind.ORDINARY
            else:
                failure_kind = FailureKind.UNIDENTIFIED
            break
        if install_rounds >= MAX_INSTALL_ROUNDS:
            failure_kind = FailureKind.CEILING
            break

        noun = "package" if len(packages) == 1 else "packages"
        dependency = "dependency" if len(packages) == 1 else "dependencies"
        qualifier = (
            f"required {noun}" if install_rounds == 0 else f"additional {dependency}"
        )
        reporter.status(
            f"Installing {len(packages)} {qualifier} "
            f"(package-install round {install_rounds + 1} of {MAX_INSTALL_ROUNDS}): "
            f"{', '.join(packages)}"
        )
        install_result = install_tinytex_packages(root, packages, env, reporter)
        attempted_packages.update(packages)
        install_rounds += 1
        if install_result.returncode != 0:
            return BuildOutcome(
                install_result.returncode,
                monotonic() - effective_request.started_at,
                pdf_snapshot(layout.pdf_path) != pdf_before,
                failure_kind=FailureKind.INSTALL_FAILED,
                missing_files=tuple(missing_files),
                unmapped_files=tuple(last_unmapped_files),
                project_files=tuple(
                    file_name
                    for file_name in missing_files
                    if file_name in project_owned_files
                ),
                primary_error=primary_latex_error(
                    layout.log_path, effective_request.tex_file, missing_files
                ),
                layout=layout,
            )
        result = run_tinytex_compile(
            effective_request.engine,
            effective_request.latexmk_args,
            root,
            force=True,
            env=env,
            reporter=reporter,
            cwd=Path.cwd(),
        )
    else:
        failure_kind = None

    elapsed = monotonic() - effective_request.started_at
    pdf_after = pdf_snapshot(layout.pdf_path)
    pdf_changed = pdf_after != pdf_before
    if result.returncode == 0:
        if pdf_after is None:
            return BuildOutcome(
                1,
                elapsed,
                pdf_changed,
                failure_kind=FailureKind.ORDINARY,
                primary_error=PrimaryError(
                    "latexmk reported success but did not produce the expected "
                    f"PDF: {layout.display_pdf}"
                ),
                layout=layout,
            )

        if lock is not None and not lock.shell_escape:
            if engine_shell_escape_mode(layout.log_path) == "unrestricted":
                host_leaks.append(
                    "The TeX engine ran with unrestricted shell escape (\\write18), which "
                    "texmini.lock does not permit (shell_escape: false); a project "
                    "latexmkrc may have changed the engine command"
                )
                return BuildOutcome(
                    1,
                    elapsed,
                    pdf_changed,
                    failure_kind=FailureKind.HERMETIC_VIOLATION,
                    primary_error=PrimaryError(f"Locked build rejected: {host_leaks[-1]}."),
                    layout=layout,
                    host_leaks=tuple(host_leaks),
                )

        if effective_request.reproducible:
            leaked_fonts = detect_system_font_leaks(
                root,
                layout.aux_dir / f"{layout.jobname}.fls",
                layout.log_path,
                project_root=_project_root_for(effective_request.tex_file),
                extra_roots=extra_managed_roots,
            )
            for font_path in leaked_fonts:
                host_leaks.append(
                    f"Loaded OS system font outside managed runtime: {font_path}"
                )
            if host_leaks:
                if effective_request.locked:
                    return BuildOutcome(
                        1,
                        elapsed,
                        pdf_changed,
                        failure_kind=FailureKind.HERMETIC_VIOLATION,
                        primary_error=PrimaryError(
                            f"Hermetic locked build rejected: {host_leaks[0]}"
                        ),
                        layout=layout,
                        host_leaks=tuple(host_leaks),
                    )
                for leak in host_leaks:
                    reporter.warning(f"Warning: Host-environment leak: {leak}")

        written_lock: Path | None = None
        if effective_request.lock:
            warnings = document_warnings(layout.log_path)
            if not incomplete_document_warnings(warnings):
                project_lock = build_project_lock(
                    root,
                    layout,
                    manifest,
                    effective_request.engine,
                    effective_shell_escape,
                    requirements,
                    attempted_packages,
                    env=env,
                    reporter=reporter,
                )
                target_lock = lockfile_path(effective_request.tex_file)
                container_image, container_platform = container_lock_fields(target_lock)
                project_lock = replace(
                    project_lock,
                    container_image=container_image,
                    container_platform=container_platform,
                )
                written_lock = write_lockfile(target_lock, project_lock)

        receipt = None
        written_receipt: Path | None = None
        if request.receipt is not None and lock is not None and request.reproducible:
            if not incomplete_document_warnings(document_warnings(layout.log_path)):
                receipt = _build_receipt(
                    request, lock, layout, env, views, extra_managed_roots
                )
                written_receipt = write_receipt(request.receipt, receipt)

        return BuildOutcome(
            0,
            elapsed,
            pdf_changed,
            layout=layout,
            host_leaks=tuple(host_leaks),
            lockfile_written=written_lock,
            receipt=receipt,
            receipt_written=written_receipt,
        )
    return BuildOutcome(
        result.returncode,
        elapsed,
        pdf_changed,
        failure_kind=failure_kind,
        missing_files=tuple(last_missing_files),
        unmapped_files=tuple(last_unmapped_files),
        project_files=tuple(
            file_name
            for file_name in last_missing_files
            if file_name in project_owned_files
        ),
        primary_error=primary_latex_error(
            layout.log_path, effective_request.tex_file, last_missing_files
        ),
        layout=layout,
    )


def _receipt_container() -> dict[str, str] | None:
    """The image a ``--container`` run was launched with, recorded only inside it."""
    from .container import IMAGE_ENV, PLATFORM_ENV, in_texmini_image

    image = os.environ.get(IMAGE_ENV, "").strip()
    if not in_texmini_image() or not image:
        return None
    return {"image": image, "platform": os.environ.get(PLATFORM_ENV, "").strip() or "linux/amd64"}


def _build_receipt(request, lock, layout, env, views, managed_roots):
    from .receipt import build_receipt, latexmkrc_in_effect
    from .view import ensure_view_cache

    # The view's writable runtime cache (luaotfload font caches) is managed state.
    cache = ensure_view_cache(views[0].path) if views else None
    managed_roots = (*managed_roots, *((cache,) if cache is not None else ()))

    return build_receipt(
        layout=layout,
        lock=lock,
        lock_path=lockfile_path(request.tex_file),
        latexmk_args=request.latexmk_args,
        tex_file=request.tex_file,
        engine=lock.engine,
        source_date_epoch=env["SOURCE_DATE_EPOCH"],
        platform=tinytex_platform_key(),
        view_key=views[0].key if views else None,
        managed_roots=managed_roots,
        latexmkrc=latexmkrc_in_effect(Path.cwd()),
        container=_receipt_container(),
    )


def run_tinytex_backend(
    engine: str,
    auto_install: bool,
    verbose: bool,
    tex_file: str,
    latexmk_args: list[str],
    started_at: float | None = None,
    reporter: Reporter | None = None,
    *,
    lock: bool = False,
    locked: bool = False,
    reproducible: bool = False,
    shell_escape: bool = False,
    explicit_engine: str | None = None,
    offline: bool = False,
    bundle: Path | str | None = None,
    receipt: Path | str | None = None,
    source_date_epoch: str | None = None,
) -> BuildOutcome:
    started_at = monotonic() if started_at is None else started_at
    reporter = reporter or Reporter(verbose)
    request = BuildRequest(
        engine,
        auto_install,
        tex_file,
        latexmk_args,
        started_at,
        lock=lock,
        locked=locked,
        reproducible=reproducible,
        shell_escape=shell_escape,
        explicit_engine=explicit_engine,
        offline=offline or bundle is not None,
        bundle=Path(bundle) if bundle is not None else None,
        receipt=Path(receipt) if receipt is not None else None,
        source_date_epoch=source_date_epoch,
    )
    with span(
        "document_build",
        engine=engine,
        auto_install=auto_install,
        locked=locked,
        reproducible=reproducible,
    ) as trace:
        outcome = _run_build(request, reporter)
        trace["returncode"] = outcome.returncode
        trace["failure_kind"] = (
            outcome.failure_kind.value if outcome.failure_kind is not None else None
        )
        return outcome


def run_document_build(
    config: CliConfig, tex_file: str, reporter: Reporter
) -> BuildOutcome:
    if config.locked and config.engine is None:
        engine = load_lockfile(lockfile_path(tex_file)).engine
    else:
        engine = resolve_engine(config.engine, tex_file, reporter)
    check_bibliography(tex_file, config.bib_files, reporter)
    return run_tinytex_backend(
        engine,
        config.auto_install,
        config.verbose,
        tex_file,
        config.latexmk_args,
        monotonic(),
        reporter,
        lock=config.lock,
        locked=config.locked,
        reproducible=config.reproducible,
        shell_escape=config.shell_escape,
        explicit_engine=config.engine,
        offline=config.offline,
        bundle=config.bundle,
    )


COMPILE_JSON_SCHEMA_VERSION = 1


def _optional_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    from .receipt import sha256_file

    try:
        return sha256_file(path)
    except OSError:
        return None


def _primary_error_dict(error: PrimaryError | None) -> dict[str, object] | None:
    if error is None:
        return None
    return {
        "file": error.file,
        "line": error.line,
        "message": error.message,
    }


def compile_error_json_payload(
    *,
    returncode: int,
    elapsed_seconds: float,
    engine: str | None,
    tex_file: str | None,
    message: str,
    failure_kind: FailureKind | None = None,
) -> dict[str, object]:
    cleaned = message[len("Error: "):] if message.startswith("Error: ") else message
    return {
        "elapsed_seconds": round(max(0.0, elapsed_seconds), 3),
        "engine": engine,
        "failure_kind": failure_kind.value if failure_kind is not None else None,
        "host_leaks": [],
        "lockfile": None,
        "log_path": None,
        "ok": False,
        "pdf_changed": False,
        "pdf_path": None,
        "pdf_sha256": None,
        "primary_error": {"file": None, "line": None, "message": cleaned},
        "receipt": None,
        "returncode": returncode,
        "schema_version": COMPILE_JSON_SCHEMA_VERSION,
        "tex_file": tex_file,
        "warnings": [],
    }


def report_build_result_json(
    outcome: BuildOutcome,
    tex_file: str,
    engine: str,
    clean: bool,
) -> tuple[int, dict[str, object]]:
    layout = outcome.layout or default_build_layout(tex_file)
    warnings = document_warnings(layout.log_path)
    incomplete_warnings = incomplete_document_warnings(warnings)
    pdf_path_str = layout.display_pdf if layout.pdf_path.is_file() else None
    pdf_sha = _optional_sha256(layout.pdf_path)

    if outcome.returncode != 0:
        exit_code = 1 if outcome.returncode == EXIT_RESERVED_PLATFORM else outcome.returncode
        log_path_str = layout.display_log if layout.log_path.is_file() else None
        payload: dict[str, object] = {
            "elapsed_seconds": round(max(0.0, outcome.elapsed_seconds), 3),
            "engine": engine,
            "failure_kind": outcome.failure_kind.value if outcome.failure_kind is not None else None,
            "host_leaks": list(outcome.host_leaks),
            "lockfile": None,
            "log_path": log_path_str,
            "ok": False,
            "pdf_changed": outcome.pdf_changed,
            "pdf_path": pdf_path_str,
            "pdf_sha256": pdf_sha,
            "primary_error": _primary_error_dict(outcome.primary_error),
            "receipt": None,
            "returncode": exit_code,
            "schema_version": COMPILE_JSON_SCHEMA_VERSION,
            "tex_file": tex_file,
            "warnings": warnings,
        }
        return exit_code, payload

    if incomplete_warnings:
        log_path_str = layout.display_log if layout.log_path.is_file() else None
        payload = {
            "elapsed_seconds": round(max(0.0, outcome.elapsed_seconds), 3),
            "engine": engine,
            "failure_kind": FailureKind.INCOMPLETE_PDF.value,
            "host_leaks": list(outcome.host_leaks),
            "lockfile": None,
            "log_path": log_path_str,
            "ok": False,
            "pdf_changed": outcome.pdf_changed,
            "pdf_path": pdf_path_str,
            "pdf_sha256": pdf_sha,
            "primary_error": {
                "file": None,
                "line": None,
                "message": (
                    f"Built {layout.display_pdf} with missing document content: "
                    "missing characters or unresolved citations or references"
                ),
            },
            "receipt": None,
            "returncode": 1,
            "schema_version": COMPILE_JSON_SCHEMA_VERSION,
            "tex_file": tex_file,
            "warnings": warnings,
        }
        return 1, payload

    if clean:
        cleanup_auxiliary_files(tex_file, layout)
    log_path_str = layout.display_log if layout.log_path.is_file() else None
    lockfile_str = (
        layout._display_path(outcome.lockfile_written)
        if outcome.lockfile_written is not None
        else None
    )
    receipt_str = (
        layout._display_path(outcome.receipt_written)
        if outcome.receipt_written is not None
        else None
    )
    payload = {
        "elapsed_seconds": round(max(0.0, outcome.elapsed_seconds), 3),
        "engine": engine,
        "failure_kind": None,
        "host_leaks": list(outcome.host_leaks),
        "lockfile": lockfile_str,
        "log_path": log_path_str,
        "ok": True,
        "pdf_changed": outcome.pdf_changed,
        "pdf_path": pdf_path_str,
        "pdf_sha256": pdf_sha,
        "primary_error": None,
        "receipt": receipt_str,
        "returncode": 0,
        "schema_version": COMPILE_JSON_SCHEMA_VERSION,
        "tex_file": tex_file,
        "warnings": warnings,
    }
    return 0, payload


def report_build_result(
    outcome: BuildOutcome,
    tex_file: str,
    clean: bool,
    verbose: bool,
    auto_install: bool,
    reporter: Reporter,
) -> int:
    layout = outcome.layout or default_build_layout(tex_file)
    if outcome.returncode != 0:
        report_failure(outcome, tex_file, auto_install, reporter)
        if outcome.returncode == EXIT_RESERVED_PLATFORM:
            # 78 is reserved for the in-image platform self-check
            # (container.EXIT_CONTAINER_PLATFORM); a latexmk status of 78 (a
            # latexmkrc's `exit 78`) is an ordinary build failure.
            return 1
        return outcome.returncode
    warnings = document_warnings(layout.log_path)
    if not verbose:
        for warning in warnings:
            reporter.warning(warning)
    elapsed = format_elapsed(outcome.elapsed_seconds)
    incomplete_warnings = incomplete_document_warnings(warnings)
    if incomplete_warnings:
        reporter.error(
            f"Built {layout.display_pdf} with missing document content in {elapsed}."
        )
        reporter.error(
            "The PDF contains missing characters or unresolved citations or references."
        )
        reporter.error("Auxiliary build files were retained for diagnosis.")
        return 1
    if outcome.pdf_changed:
        reporter.status(f"Built {layout.display_pdf} in {elapsed}")
        if not clean:
            reporter.status(
                "Build files retained for faster rebuilds; use --clean to remove them."
            )
    else:
        reporter.status(f"{layout.display_pdf} is up to date ({elapsed})")
    if outcome.lockfile_written is not None:
        reporter.status(f"Wrote {layout._display_path(outcome.lockfile_written)}")
    if outcome.receipt_written is not None:
        reporter.status(f"Wrote {layout._display_path(outcome.receipt_written)}")
    if clean:
        cleanup_auxiliary_files(tex_file, layout)
        reporter.status("Removed auxiliary build files.")
    return 0
