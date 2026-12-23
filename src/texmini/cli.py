from __future__ import annotations

import os
import sys
from time import monotonic

from texmini import __version__


def print_help() -> None:
    print(
        """Usage: texmini [--engine pdflatex|lualatex|xelatex] [OPTIONS] [document.tex] [refs.bib ...]
       texmini install-tinytex [--verbose]
       texmini cache info|prune [--days N]|clean
       texmini bundle [--include-runtime] [--platform KEY | --all-platforms] [-o PATH] [--json] document.tex
       texmini verify [--json] [--receipt=PATH] [--keep] [--offline | --bundle PATH] document.tex

Compile a LaTeX document with a private TinyTeX runtime.
pdfLaTeX is the default fully self-contained hermetic engine; lualatex and xelatex are opt-in.

Options:
  --engine ENGINE   Select pdflatex (default), lualatex, or xelatex.
  --lock            Write or update texmini.lock beside the document after a successful build.
  --locked          Enforce texmini.lock (snapshot, packages, revisions) without drift.
  --reproducible    Deterministic PDF timestamps (SOURCE_DATE_EPOCH) and host-leak checks.
  --hermetic        Alias for --reproducible.
  --clean           Remove auxiliary files after a successful build.
  --watch           Rebuild when project files change; do not launch a viewer.
  --shell-escape    Allow the document to run external commands.
  --verbose         Show complete TeX, latexmk, and package-manager output.
  --json            Emit one JSON build summary to stdout (progress goes to stderr).
  --no-install      Do not install missing TeX Live packages.
  --offline         With --locked: never use the network (installed runtime and store only).
  --bundle PATH     With --locked: install locked packages (and the runtime, if bundled)
                    only from a verified archival bundle; implies --offline.
  --receipt[=PATH]  With --locked --reproducible: write a build receipt (input and
                    PDF SHA-256s, TeX closure, settings) to PATH, by default
                    <jobname>.receipt.json beside the document.
  --container       Build inside a digest-pinned Linux container (docker or podman).
                    The image comes from --container-image or texmini.lock.
  --container-image REF
                    Image for --container, pinned as REGISTRY/IMAGE@sha256:<digest>.
  --container-platform OS/ARCH
                    Container platform (default: texmini.lock, else linux/amd64).
  --version         Print the texMini version.

Subcommands:
  install-tinytex   Install the private TinyTeX runtime for this snapshot.
  cache             Inspect or prune locked-build views and the package store.
  bundle            Export an offline archival bundle of the locked TeX closure.
  verify            Rebuild from a receipt and check byte-identical reproduction.

A subcommand is recognized only as the first argument (after --verbose). To
compile a document whose name matches a subcommand, include its extension,
for example `texmini cache.tex`.

The latexmk option -pvc is accepted as an alias for --watch. All other
arguments are passed through to latexmk."""
    )


CACHE_HELP = """Usage: texmini cache info
       texmini cache prune [--days N]
       texmini cache clean

Locked builds (--locked) compile in isolated TeX views composed from the
pristine TinyTeX baseline plus the packages in texmini.lock. Views and the
package store live in the runtime's state directory (TEXMINI_STATE_DIR, or
the directory containing the TinyTeX runtime).

  info              List state directories, package-store size, and views.
  prune [--days N]  Remove views unused for N days (default 30), unreferenced
                    store entries, and stale temporary directories.
  clean             Remove all views, store entries, and cached databases.
                    The managed TinyTeX runtime itself is left untouched."""


def parse_args(argv: list[str]) -> CliConfig:
    from .model import ENGINE_ARGS, CliConfig, InvalidArgumentsError

    engine = os.environ.get("TEXMINI_ENGINE")
    clean = os.environ.get("TEXMINI_CLEAN", "false").lower() == "true"
    verbose = False
    auto_install = os.environ.get("TEXMINI_AUTO_INSTALL", "true").lower() != "false"
    watch = False
    shell_escape = False
    lock = False
    locked = False
    reproducible = os.environ.get("TEXMINI_REPRODUCIBLE", "false").lower() == "true"
    latexmk_args: list[str] = []
    bib_files: list[str] = []
    tex_file: str | None = None
    view_none = False
    offline = False
    bundle: str | None = None
    container = False
    container_image: str | None = None
    container_platform: str | None = None
    receipt: str | None = None
    as_json = False

    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--backend" or arg.startswith("--backend="):
            raise InvalidArgumentsError(
                "Error: --backend is no longer supported; texMini always uses managed TinyTeX."
            )
        if arg == "--engine":
            if index + 1 >= len(argv):
                raise InvalidArgumentsError(
                    "Error: --engine requires pdflatex, lualatex, or xelatex."
                )
            engine = argv[index + 1]
            index += 2
            continue
        if arg.startswith("--engine="):
            engine = arg.split("=", 1)[1]
            index += 1
            continue
        if arg == "--clean":
            clean = True
            index += 1
            continue
        if arg == "--offline":
            offline = True
            index += 1
            continue
        if arg == "--bundle":
            if index + 1 >= len(argv):
                raise InvalidArgumentsError("Error: --bundle requires a bundle path.")
            bundle = argv[index + 1]
            index += 2
            continue
        if arg.startswith("--bundle="):
            bundle = arg.split("=", 1)[1]
            if not bundle:
                raise InvalidArgumentsError("Error: --bundle requires a bundle path.")
            index += 1
            continue
        if arg == "--container":
            container = True
            index += 1
            continue
        if arg == "--receipt" or arg.startswith("--receipt="):
            receipt = arg.split("=", 1)[1] if "=" in arg else ""
            if arg.startswith("--receipt=") and not receipt:
                raise InvalidArgumentsError("Error: --receipt= requires a path.")
            index += 1
            continue
        if arg in {"--container-image", "--container-platform"} or arg.startswith(
            ("--container-image=", "--container-platform=")
        ):
            option, separator, value = arg.partition("=")
            if not separator:
                if index + 1 >= len(argv):
                    raise InvalidArgumentsError(f"Error: {option} requires a value.")
                value = argv[index + 1]
                index += 1
            if not value:
                raise InvalidArgumentsError(f"Error: {option} requires a value.")
            if option == "--container-image":
                container_image = value
            else:
                container_platform = value
            index += 1
            continue
        if arg in {"--watch", "-pvc"}:
            watch = True
            index += 1
            continue
        if arg in {"--shell-escape", "-shell-escape"}:
            shell_escape = True
            latexmk_args.append("-shell-escape")
            index += 1
            continue
        if arg == "--lock":
            lock = True
            index += 1
            continue
        if arg == "--locked":
            locked = True
            index += 1
            continue
        if arg in {"--reproducible", "--hermetic"}:
            reproducible = True
            index += 1
            continue
        if arg == "--verbose":
            verbose = True
            index += 1
            continue
        if arg == "--json":
            as_json = True
            index += 1
            continue
        if arg == "--no-install":
            auto_install = False
            index += 1
            continue
        if arg == "-view=none":
            view_none = True
            index += 1
            continue
        if arg in {"-pv", "-new-viewer", "-new-viewer-"} or arg.startswith("-view="):
            raise InvalidArgumentsError(
                "Error: texMini watch mode does not launch or control a PDF viewer."
            )
        if arg.startswith("-pvctimeout"):
            raise InvalidArgumentsError(
                "Error: latexmk preview timeout options are not supported by texMini watch mode."
            )
        if arg.endswith(".tex"):
            if tex_file is not None:
                raise InvalidArgumentsError(
                    f"Error: Multiple .tex files specified: {tex_file} and {arg}"
                )
            tex_file = arg
            latexmk_args.append(arg)
            index += 1
            continue
        if arg.endswith(".bib"):
            bib_files.append(arg)
            index += 1
            continue
        latexmk_args.append(arg)
        index += 1

    if engine is not None and engine not in ENGINE_ARGS:
        raise InvalidArgumentsError("Error: --engine must be pdflatex, lualatex, or xelatex.")
    if clean and watch:
        raise InvalidArgumentsError(
            "Error: --clean cannot be combined with --watch because watch mode retains build state."
        )
    if lock and locked:
        raise InvalidArgumentsError("Error: --lock and --locked cannot be combined.")
    if lock and watch:
        raise InvalidArgumentsError("Error: --lock cannot be combined with --watch.")
    if (offline or bundle is not None) and not locked:
        flag = "--bundle" if bundle is not None else "--offline"
        raise InvalidArgumentsError(
            f"Error: {flag} requires --locked; only locked builds can run without "
            "network access."
        )
    if (container_image is not None or container_platform is not None) and not container:
        raise InvalidArgumentsError(
            "Error: --container-image and --container-platform require --container."
        )
    if container and watch:
        raise InvalidArgumentsError("Error: --container cannot be combined with --watch.")
    if as_json and watch:
        raise InvalidArgumentsError("Error: --json cannot be combined with --watch.")
    if receipt is not None:
        if lock or watch:
            raise InvalidArgumentsError(
                f"Error: --receipt cannot be combined with {'--lock' if lock else '--watch'}."
            )
        if not (locked and reproducible):
            raise InvalidArgumentsError(
                "Error: --receipt requires --locked --reproducible; only locked "
                "reproducible builds can be verified. Run "
                "`texmini --locked --reproducible --receipt document.tex`."
            )
    if view_none and not watch:
        latexmk_args.append("-view=none")

    return CliConfig(
        engine,
        clean,
        verbose,
        auto_install,
        watch,
        shell_escape,
        latexmk_args,
        bib_files,
        tex_file,
        lock=lock,
        locked=locked,
        reproducible=reproducible,
        offline=offline or bundle is not None,
        bundle=bundle,
        container=container,
        container_image=container_image,
        container_platform=container_platform,
        receipt=receipt,
        as_json=as_json,
    )


def run_tinytex_backend(*args: object, **kwargs: object):
    from .build import run_tinytex_backend as run

    return run(*args, **kwargs)


def install_tinytex(verbose: bool = False) -> int:
    from .runtime import install_tinytex as install

    return install(verbose)


def _install_tinytex_command(args: list[str], verbose: bool) -> int:
    if args:
        print("Error: install-tinytex only accepts --verbose.", file=sys.stderr)
        return 1
    return install_tinytex(verbose)


def _cache_command(args: list[str], verbose: bool) -> int:
    from .view import cache_info, cache_state_dirs, clean_cache, prune_cache

    if not args or args[0] in {"--help", "-h"}:
        print(CACHE_HELP)
        return 0 if args else 1
    action, options = args[0], args[1:]
    state_dirs = cache_state_dirs()
    if action == "info" and not options:
        lines = cache_info(state_dirs)
        print("\n".join(lines) if lines else "No texMini state directories found.")
        return 0
    if action == "prune":
        days = 30.0
        if options:
            value = None
            if len(options) == 2 and options[0] == "--days":
                value = options[1]
            elif len(options) == 1 and options[0].startswith("--days="):
                value = options[0].split("=", 1)[1]
            try:
                days = float(value) if value is not None else -1.0
            except ValueError:
                days = -1.0
            if days < 0:
                print("Error: cache prune accepts only --days N (N >= 0).", file=sys.stderr)
                return 1
        counts = prune_cache(state_dirs, days)
        print(
            f"Removed {counts['views']} unused views, {counts['store']} store entries, "
            f"{counts['temporary']} temporary items, "
            f"{counts.get('runtime_caches', 0)} view runtime caches, and "
            f"{counts.get('cache', 0)} cached bundle downloads."
        )
        _report_skipped(counts)
        return 0
    if action == "clean" and not options:
        counts = clean_cache(state_dirs)
        print(
            f"Removed {counts['views']} views, {counts['store']} store entries, "
            f"{counts.get('runtime_caches', 0)} view runtime caches, and "
            f"{counts.get('cache', 0)} cached bundle downloads. "
            "The managed TinyTeX runtime and baseline record were left untouched."
        )
        _report_skipped(counts)
        return 0
    print(f"Error: Unknown cache command: {' '.join(args)}\n", file=sys.stderr)
    print(CACHE_HELP, file=sys.stderr)
    return 1


BUNDLE_HELP = """Usage: texmini bundle [OPTIONS] document.tex

Export the locked TeX closure of a document (texmini.lock beside it) as a
deterministic offline archive: the lockfile, the snapshot's package database
pinned by tlpdb_sha256, and the containers of the locked packages that the
TinyTeX baseline does not provide. Build from it with
`texmini --locked --bundle PATH document.tex`, which verifies every member
before use and never touches the network.

Options:
  -o, --output PATH   Write to PATH: a .tar archive, or otherwise a new directory
                      (default: <document>-texmini-bundle.tar beside the document).
  --include-runtime   Also include the pinned TinyTeX archive of each platform so
                      the bundle builds on a machine with no runtime installed.
  --platform KEY      Bundle for platform KEY (repeatable; default: this platform).
                      Keys: darwin, linux-x86_64, linux-arm64, linuxmusl-x86_64,
                      windows-x86_64.
  --all-platforms     Bundle for every supported platform.
  --json              Print a JSON summary (output, sha256, and the bundle index).
  --verbose           Show detailed progress."""


def _stderr_reporter_class():
    from .reporting import Reporter

    class StderrReporter(Reporter):
        def status(self, message: str) -> None:
            print(message, file=sys.stderr, flush=True)

        def stream_output(self, chunk: str) -> None:
            print(chunk, end="", file=sys.stderr, flush=True)

    return StderrReporter


BUNDLE_JSON_SCHEMA_VERSION = 1


def _bundle_command(args: list[str], verbose: bool) -> int:
    import json

    from .bundle import PLATFORM_ARCHITECTURES, create_bundle
    from .model import FailureKind, InvalidArgumentsError, TexMiniError
    from .reporting import Reporter

    _StderrReporter = _stderr_reporter_class()
    reporter = Reporter(verbose)
    if not args or args[0] in {"--help", "-h"}:
        print(BUNDLE_HELP)
        return 0 if args else 1
    output: str | None = None
    platforms: list[str] = []
    all_platforms = False
    include_runtime = False
    as_json = "--json" in args
    tex_file: str | None = None
    index = 0
    try:
        while index < len(args):
            arg = args[index]
            if arg in {"-o", "--output", "--platform"}:
                if index + 1 >= len(args):
                    raise InvalidArgumentsError(f"Error: {arg} requires a value.")
                value = args[index + 1]
                if arg == "--platform":
                    platforms.append(value)
                else:
                    output = value
                index += 2
                continue
            if arg.startswith("--output="):
                output = arg.split("=", 1)[1]
                if not output:
                    raise InvalidArgumentsError("Error: --output= requires a value.")
            elif arg.startswith("--platform="):
                value = arg.split("=", 1)[1]
                if not value:
                    raise InvalidArgumentsError("Error: --platform= requires a value.")
                platforms.append(value)
            elif arg == "--all-platforms":
                all_platforms = True
            elif arg == "--include-runtime":
                include_runtime = True
            elif arg == "--json":
                as_json = True
            elif arg.endswith(".tex") and tex_file is None:
                tex_file = arg
            else:
                raise InvalidArgumentsError(f"Error: Unknown bundle argument: {arg}")
            index += 1
        if tex_file is None:
            raise InvalidArgumentsError("Error: texmini bundle requires a document.tex argument.")
        if all_platforms and platforms:
            raise InvalidArgumentsError("Error: --platform and --all-platforms cannot be combined.")
        selected = sorted(PLATFORM_ARCHITECTURES) if all_platforms else platforms or None
        # Progress goes to stderr when stdout carries JSON.
        reporter = _StderrReporter(verbose) if as_json else Reporter(verbose)
        result = create_bundle(
            tex_file,
            output,
            platforms=selected,
            include_runtime=include_runtime,
            reporter=reporter,
        )
    except TexMiniError as error:
        if as_json:
            raw_message = str(error)
            cleaned = (
                raw_message[len("Error: "):]
                if raw_message.startswith("Error: ")
                else raw_message
            )
            error_kind = getattr(error, "kind", None) or FailureKind.RUNTIME_ERROR
            print(
                json.dumps(
                    {
                        "bundle": None,
                        "failure_kind": error_kind.value,
                        "format": None,
                        "message": cleaned,
                        "ok": False,
                        "output": None,
                        "returncode": 1,
                        "schema_version": BUNDLE_JSON_SCHEMA_VERSION,
                        "sha256": None,
                        "size": None,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(str(error), file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(
            {
                "bundle": result.index,
                "failure_kind": None,
                "format": result.format,
                "message": None,
                "ok": True,
                "output": os.fspath(result.output),
                "returncode": 0,
                "schema_version": BUNDLE_JSON_SCHEMA_VERSION,
                "sha256": result.sha256,
                "size": result.size,
            },
            indent=2,
            sort_keys=True,
        ))
    else:
        reporter.status(
            f"Wrote {result.output} ({result.format}, {result.size / 1e6:.1f} MB, "
            f"sha256 {result.sha256})"
        )
    return 0


def receipt_target(value: str, tex_file: str, latexmk_args: list[str]):
    """Where --receipt writes: PATH, or <jobname>.receipt.json beside the document."""
    from pathlib import Path

    from .receipt import default_receipt_path

    if value:
        return Path(value).resolve()
    jobname = None
    for index, arg in enumerate(latexmk_args):
        if arg.startswith(("-jobname=", "--jobname=")):
            jobname = arg.split("=", 1)[1]
        elif arg in {"-jobname", "--jobname"} and index + 1 < len(latexmk_args):
            jobname = latexmk_args[index + 1]
    return default_receipt_path(tex_file, jobname)


VERIFY_HELP = """Usage: texmini verify [OPTIONS] document.tex

Check that a document's build receipt (written by
`texmini --locked --reproducible --receipt document.tex`) still describes the
project, and that a fresh build reproduces its PDF byte for byte.

Checks, in order (the first failing stage stops verification):
  receipt      the receipt exists and parses
  lock         texmini.lock matches the receipt's lock_sha256
  inputs       every recorded project input still has its recorded SHA-256
  pdf_on_disk  the PDF beside the document, if present, is the receipt's PDF
  rebuild      a --locked --reproducible build of exactly the recorded inputs,
               copied to a temporary directory with the receipt's
               SOURCE_DATE_EPOCH, succeeds with no host leaks or missing content
  pdf_sha256   the rebuilt PDF is byte-identical to the receipt's

A receipt made with --container is rebuilt in the same container image.
verify never writes inside the project; the temporary build is removed.

Options:
  --json            Print a JSON report on stdout (progress goes to stderr).
  --receipt=PATH    Read the receipt from PATH (default: <document>.receipt.json).
  --keep            Keep the temporary rebuild directory and print its path.
  --offline         Do not use the network (installed runtime and store only).
  --bundle PATH     Install locked packages only from a verified archival bundle.
  --verbose         Show the rebuild's complete output.

Exit status:
  0  verified: inputs match and the PDF was reproduced byte for byte
  1  not verified: an input, the lock, the PDF on disk, or the rebuild differs
     from the receipt, or the rebuild failed
  2  usage error, or the receipt is missing or invalid
  3  inconclusive: the PDF differs but the receipt was produced on another
     platform or in a container that is not available here"""


def _verify_command(args: list[str], verbose: bool) -> int:
    from .model import TexMiniError
    from .reporting import Reporter
    from .verify import EXIT_USAGE, VerifyResult, render_human, to_json, verify_document

    if args and args[0] in {"--help", "-h"}:
        print(VERIFY_HELP)
        return 0
    as_json = "--json" in args
    keep = offline = False
    receipt: str | None = None
    bundle: str | None = None
    tex_file: str | None = None
    index = 0
    try:
        while index < len(args):
            arg = args[index]
            if arg == "--json":
                as_json = True
            elif arg == "--keep":
                keep = True
            elif arg == "--offline":
                offline = True
            elif arg.startswith("--receipt="):
                receipt = arg.split("=", 1)[1]
            elif arg in {"--receipt", "--bundle"}:
                if index + 1 >= len(args):
                    raise TexMiniError(f"Error: {arg} requires a path.")
                if arg == "--receipt":
                    receipt = args[index + 1]
                else:
                    bundle = args[index + 1]
                index += 1
            elif arg.startswith("--bundle="):
                bundle = arg.split("=", 1)[1]
            elif arg.endswith(".tex") and tex_file is None:
                tex_file = arg
            else:
                raise TexMiniError(f"Error: Unknown verify argument: {arg}")
            index += 1
        if tex_file is None:
            raise TexMiniError("Error: texmini verify requires a document.tex argument.")
        if receipt == "" or bundle == "":
            raise TexMiniError("Error: --receipt and --bundle require a path.")
    except TexMiniError as error:
        if as_json:
            usage = VerifyResult(document=tex_file or "", receipt=receipt or "")
            usage.status = "error"
            usage.message = str(error)
            print(to_json(usage))
        else:
            print(str(error), file=sys.stderr)
        print("Run `texmini verify --help` for usage.", file=sys.stderr)
        return EXIT_USAGE
    reporter = _stderr_reporter_class()(verbose) if as_json else Reporter(verbose)
    try:
        result = verify_document(
            tex_file,
            receipt_path=receipt,
            keep=keep,
            offline=offline or bundle is not None,
            bundle=bundle,
            verbose=verbose,
            reporter=reporter,
        )
    except KeyboardInterrupt:
        print("Interrupted; the temporary rebuild was removed.", file=sys.stderr)
        return 130
    if as_json:
        print(to_json(result))
    else:
        for line in render_human(result):
            print(line)
    return result.exit_code


def _report_skipped(counts: dict[str, int]) -> None:
    if counts.get("skipped"):
        print(
            f"Skipped {counts['skipped']} directories that are not texMini state "
            "directories (no .texmini-state marker).",
            file=sys.stderr,
        )


# Subcommands are dispatched only from the first argument (after --verbose).
# Milestones that add subcommands register them here.
SUBCOMMANDS = {
    "install-tinytex": "_install_tinytex_command",
    "cache": "_cache_command",
    "bundle": "_bundle_command",
    "verify": "_verify_command",
}


def _split_subcommand(argv: list[str]) -> tuple[str, list[str], bool] | None:
    index = 0
    while index < len(argv) and argv[index] == "--verbose":
        index += 1
    if index < len(argv) and argv[index] in SUBCOMMANDS:
        rest = argv[index + 1:]
        verbose = index > 0 or "--verbose" in rest
        return argv[index], [arg for arg in rest if arg != "--verbose"], verbose
    return None


def _main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    subcommand = _split_subcommand(argv)
    if subcommand is not None:
        name, args, verbose = subcommand
        return globals()[SUBCOMMANDS[name]](args, verbose)
    if "--help" in argv or "-h" in argv:
        print_help()
        return 0
    if "--version" in argv:
        print(__version__)
        return 0

    from .build import (
        compile_error_json_payload,
        report_build_result,
        report_build_result_json,
    )
    from .model import TexMiniError
    from .project import (
        check_bibliography,
        clear_source_cache,
        detect_tex_file,
        resolve_engine,
    )
    from .reporting import Reporter
    from .watch import watch_document

    clear_source_cache()

    started_at = monotonic()
    as_json = "--json" in argv
    reporter = (
        _stderr_reporter_class()("--verbose" in argv)
        if as_json
        else Reporter("--verbose" in argv)
    )
    detected_tex_file: str | None = None
    engine: str | None = None
    try:
        config = parse_args(argv)
        as_json = config.as_json
        reporter = (
            _stderr_reporter_class()(config.verbose)
            if as_json
            else Reporter(config.verbose)
        )
        if not config.container and os.environ.get("TEXMINI_CONTAINER_PLATFORM"):
            # Inside texMini's image: refuse to build on another platform than
            # the host required (an engine that ignored --platform).
            from .container import check_container_platform

            check_container_platform()
        detected_tex_file = detect_tex_file(
            config.latexmk_args, config.tex_file, reporter
        )
        if config.container:
            from .container import run_texmini_in_container

            return run_texmini_in_container(config, argv, detected_tex_file, reporter)
        if config.watch:
            return watch_document(config, detected_tex_file, reporter)
        if config.locked and config.engine is None:
            from .lockfile import load_lockfile, lockfile_path

            engine = load_lockfile(lockfile_path(detected_tex_file)).engine
        else:
            engine = resolve_engine(config.engine, detected_tex_file, reporter)
        check_bibliography(detected_tex_file, config.bib_files, reporter)
        backend_kwargs: dict[str, object] = {}
        if (
            config.lock
            or config.locked
            or config.reproducible
            or config.shell_escape
            or config.engine is not None
        ):
            backend_kwargs = {
                "lock": config.lock,
                "locked": config.locked,
                "reproducible": config.reproducible,
                "shell_escape": config.shell_escape,
                "explicit_engine": config.engine,
            }
            if config.offline:
                backend_kwargs["offline"] = True
            if config.bundle is not None:
                backend_kwargs["bundle"] = config.bundle
            if config.receipt is not None:
                backend_kwargs["receipt"] = receipt_target(
                    config.receipt, detected_tex_file, config.latexmk_args
                )
        outcome = run_tinytex_backend(
            engine,
            config.auto_install,
            config.verbose,
            detected_tex_file,
            config.latexmk_args,
            started_at,
            reporter,
            **backend_kwargs,
        )
    except TexMiniError as error:
        from .model import FailureKind

        error_kind = getattr(error, "kind", None) or FailureKind.RUNTIME_ERROR
        exit_code = 1
        if error_kind == FailureKind.CONTAINER_PLATFORM:
            from .container import EXIT_CONTAINER_PLATFORM

            exit_code = EXIT_CONTAINER_PLATFORM
        if as_json:
            import json

            payload = compile_error_json_payload(
                returncode=exit_code,
                elapsed_seconds=monotonic() - started_at,
                engine=engine,
                tex_file=detected_tex_file,
                message=str(error),
                failure_kind=error_kind,
            )
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            reporter.error(str(error))
        return exit_code

    if as_json:
        import json

        exit_code, payload = report_build_result_json(
            outcome,
            detected_tex_file,
            engine,
            config.clean,
        )
        print(json.dumps(payload, indent=2, sort_keys=True))
        return exit_code

    return report_build_result(
        outcome,
        detected_tex_file,
        config.clean,
        config.verbose,
        config.auto_install,
        reporter,
    )


def _traced_main(argv: list[str] | None) -> int:
    if not os.environ.get("TEXMINI_TRACE"):
        return _main(argv)
    from ._trace import span

    with span("cli") as trace:
        result = _main(argv)
        trace["returncode"] = result
        return result


def main(argv: list[str] | None = None) -> int:
    """CLI entry point.

    Ctrl-C (KeyboardInterrupt) exits 130 with "Interrupted.". On POSIX,
    SIGTERM and SIGHUP take the same clean-up path (child processes and
    containers are stopped, temporary directories removed) and exit with
    128 + the signal number: 143 for SIGTERM, 129 for SIGHUP.
    """
    from ._process import EXIT_INTERRUPTED, Terminated, termination_signals

    with termination_signals():
        try:
            return _traced_main(argv)
        except KeyboardInterrupt:
            print("Interrupted.", file=sys.stderr)
            return EXIT_INTERRUPTED
        except Terminated as terminated:
            import signal

            print(f"Terminated ({signal.Signals(terminated.signum).name}).", file=sys.stderr)
            return terminated.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
