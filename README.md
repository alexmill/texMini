# texMini

**Real TeX Live without distribution management—fast, reproducible LaTeX for humans and AI agents.**

Compile any existing LaTeX paper, thesis, or slide deck with one command. No 5 GB distribution installer, no Overleaf lock-in, no markup rewrite, and no silent package drift.

- **Zero-install LaTeX:** Run `uvx texmini paper.tex` on ordinary `pdfLaTeX`, `LuaLaTeX`, or `XeLaTeX` projects (BibTeX/Biber, `latexmkrc`, indices, glossaries, Beamer). texMini provisions only the packages your paper needs into a private `~/.texmini` runtime.
- **Byte-identical reproducibility:** Pin exact TeX Live snapshots and package revisions in `texmini.lock`, compile in isolated views (`--locked --reproducible`), record canonical receipts (`--receipt`), verify reproduction with `texmini verify`, and export air-gapped archives with `texmini bundle`.
- **Built for AI agents & CI:** Pass `--json` to emit a single parseable JSON object on every exit path, fail loudly on incomplete PDFs (missing glyphs or unresolved citations), and drop in [`skills/texmini/SKILL.md`](skills/texmini/SKILL.md) or the [10-line GitHub Actions workflow](docs/ci-verification.md#quick-start-10-line-github-actions-workflow).
- **Native speed, optional containers:** Stay native with `uvx texmini` for daily writing; escalate to `--container` (Docker, Podman, or Apple `container`) with digest-pinned Linux images whenever you need cross-OS / cross-CPU byte-identity.

## Quick start

### 1. Compile any paper (no TeX install required)

Install [uv](https://docs.astral.sh/uv/), open your LaTeX project, and run:

```bash
uvx texmini paper.tex
```

Your PDF appears beside the source. For everyday use, install the command once:

```bash
uv tool install texmini
texmini paper.tex              # incremental rebuilds stay fast
texmini --watch paper.tex      # rebuild on save (no viewer hijacking)
```

### 2. Lock, verify, and archive a paper

```bash
texmini --lock paper.tex                                # write texmini.lock
texmini --locked --reproducible --receipt paper.tex     # isolated build + paper.receipt.json
texmini verify paper.tex                                # verify inputs & byte-identical PDF
texmini bundle --include-runtime paper.tex              # air-gapped offline archive
```

### 3. Use from AI agents and CI

```bash
uvx texmini --json paper.tex                            # single JSON object on stdout
uvx texmini verify --json paper.tex                     # 0 verified, 1 mismatch, 2 error, 3 inconclusive
```

### Documentation map

| Guide | What it covers |
| --- | --- |
| [Receipts, verification & CI](docs/ci-verification.md) | 10-line GitHub Actions workflow, `--receipt`, `texmini verify`, tracked-ledger model |
| [Archival bundles](docs/archival-bundles.md) | `texmini bundle`, `--offline`, air-gapped `--bundle` verification |
| [Container builds](docs/containers.md) | `--container` with Docker, Podman, and Apple `container` (`@sha256` pinning) |
| [Artifact & protocol specs](docs/specs.md) | 1-page reference schemas for `texmini.lock`, receipts, bundles, manifests, and `--json` |
| [Agent skill (`SKILL.md`)](skills/texmini/SKILL.md) | Drop-in skill for Claude Code, Codex, Cursor, and Antigravity |
| [Guiding principles](docs/guiding-principles.md) & [Diagnostic boundary](docs/diagnostic-responsibility.md) | Architecture north star and what texMini will (and will never) touch automatically |

## How it works

```text
paper.tex  ──▶  texmini  ──▶  auto-detect + install what is missing  ──▶  paper.pdf
```

texMini keeps a private [TinyTeX](https://yihui.org/tinytex/) runtime under `~/.texmini`. It leaves any system-wide TeX installation alone and adds packages only when your projects need them.

It supports pdfLaTeX, LuaLaTeX, XeLaTeX, bibliographies, indices, glossaries, and nomenclatures through `latexmk`. Existing projects keep using ordinary LaTeX; no new document language or project configuration is required.

## What texMini resolves automatically

texMini supplies missing parts of the TeX environment needed to build your document. When it can identify a missing dependency and the TeX Live package that provides it, it installs that package into its private runtime and retries the same build.

- **Classes and packages:** missing document classes, LaTeX packages, and their supporting files available through TeX Live.
- **Language support:** missing Babel language definitions, including supported language aliases.
- **TeX fonts:** missing font definitions, metrics, and font files. This includes on-demand CM-Super installation when texMini can establish that the document needs its missing scalable font files.
- **Bibliographies and other build tools:** missing bibliography and citation styles, plus supported tools such as BibTeX, Biber, MakeIndex, and Xindy when the project requires them.

You do not need to install a separate TeX distribution or choose these packages ahead of time. Downloads happen as needed, and installed packages are reused across projects. Use `--no-install` to compile without adding packages.

### Where it stops

Automatic recovery preserves your source files, selected engine, build options, and permissions. texMini leaves the following decisions to you:

- **Document fixes:** correcting LaTeX syntax, unknown commands, misspelled options, or citation data; supplying missing chapters, images, bibliography files, or local templates.
- **Build choices:** switching engines, selecting a different font, changing package options, or overriding project-specific font maps and build rules.
- **External setup:** installing operating-system fonts or programs, such as Ghostscript, and granting shell escape with `--shell-escape`.

An error that *might* be fixed by installing a package is not enough. texMini leaves uncertain dependencies and project-owned files alone. It keeps retrying while it can identify another missing dependency to install; when no further automatic recovery is justified, it stops and shows the TeX error and log location.

A generated PDF is not always a complete build: missing characters or unresolved citations or references produce a nonzero exit status, with the PDF and logs retained for inspection.

## Requirements and disk use

- **All platforms:** [uv](https://docs.astral.sh/uv/) and internet access while texMini downloads its runtime or missing packages.
- **Windows x86-64:** no additional required system dependency.
- **macOS and Linux:** Perl, which is usually already installed. texMini checks for it before downloading anything.
- **Disk space:** roughly 300–350 MB for the initial managed runtime under `~/.texmini`, growing as documents need more packages.
- **Optional:** GnuPG enables TeX Live repository signature verification. Without it, texMini shows an advisory and the build continues. Install GnuPG through Homebrew on macOS, your operating system package manager on Linux, or a Windows GnuPG distribution.

## What happens during a build

Running:

```bash
texmini paper.tex
```

causes texMini to:

1. Select `paper.tex`, or find the unique top-level `.tex` file that declares a document class.
2. Recursively check local inputs, classes, and packages for required TeX files and build tools.
3. Install the private TinyTeX runtime if it does not exist.
4. Compile with managed `latexmk` and the selected engine, using pdfLaTeX by default.
5. Check failed builds for identifiable missing dependencies, install their TeX Live packages, and retry without changing the document or build options.
6. Continue installing and retrying while each round discovers a new package, with a 20-round safety ceiling.
7. Write the PDF to the effective `latexmk` output location and retain incremental build state by default.

For a path such as `docs/paper.tex`, texMini uses `latexmk -cd`, so sibling bibliographies, included files, logs, auxiliary state, and `paper.pdf` remain with the source. A root-level `latexmkrc` still loads and can configure the project.

Package mappings are cached per snapshot in `~/.texmini/runtimes/<snapshot_id>/package-map.json`. Package installation modifies only texMini's private TinyTeX tree.

Each managed runtime lives under `~/.texmini/runtimes/<snapshot_id>/TinyTeX` with metadata in `.texmini-runtime.json` recording its snapshot ID, source release, repository, and digests. Keeping runtimes snapshot-scoped prevents drift across texMini releases and projects. Legacy `~/.texmini/TinyTeX` directories are detected and left untouched.

If a directory contains exactly one top-level `.tex` document, the filename is optional:

```bash
texmini
```

## Engines and options

```text
texmini [install-tinytex] [--engine pdflatex|lualatex|xelatex] [OPTIONS] [document.tex] [refs.bib ...]
```

Examples:

```bash
texmini paper.tex
texmini docs/paper.tex
texmini --engine lualatex paper.tex
texmini --engine xelatex paper.tex
texmini --watch paper.tex
texmini --shell-escape minted-paper.tex
texmini -synctex=1 paper.tex
texmini --clean paper.tex
texmini --verbose paper.tex
texmini paper.tex references.bib
```

Options:

- `--engine ENGINE`: select `pdflatex` (hermetic default), `lualatex`, or `xelatex`.
- `--lock`: write or update `texmini.lock` beside the root `.tex` file after a successful build.
- `--locked`: build strictly from `texmini.lock` in an isolated TeX view (pristine TinyTeX baseline plus exactly the locked packages; fail on drift).
- `--reproducible` (`--hermetic`): set deterministic PDF timestamps (`SOURCE_DATE_EPOCH`, `FORCE_SOURCE_DATE=1`, `TZ=UTC`) and check for host-environment leaks.
- `--clean`: remove supported auxiliary files after a successful build.
- `--watch`: rebuild when project files change without launching a PDF viewer. `-pvc` is an alias.
- `--shell-escape`: permit the document to run external commands. `-shell-escape` is an alias.
- `--verbose`: show complete TeX, `latexmk`, Biber, and package-manager output.
- `--json`: emit a single machine-readable JSON summary to stdout on both success and failure (all progress and `--verbose` transcripts go to stderr).
- `--no-install`: do not install missing TeX Live packages.
- `--offline` (with `--locked`): never use the network; the runtime and locked packages must already be installed.
- `--bundle PATH` (with `--locked`): take the runtime and locked packages only from a verified [archival bundle](docs/archival-bundles.md); implies `--offline`.
- `--receipt[=PATH]` (with `--locked --reproducible`): write a [build receipt](docs/ci-verification.md) beside the document.
- `--version`: print the texMini version.

Arguments not handled by texMini are passed to managed `latexmk`. `-view=none` is accepted with watch mode, but texMini rejects options that would launch or control a viewer.

Prepare the managed runtime without compiling a document:

```bash
texmini install-tinytex
```

## Bibliographies

texMini distinguishes the usual bibliography workflows and installs the required backend automatically:

- `\bibliography`, `\bibliographystyle`, and `natbib` use BibTeX.
- BibLaTeX uses Biber by default.
- BibLaTeX with `backend=bibtex` uses BibTeX.
- Missing TeX Live bibliography styles can be installed automatically. Missing project-local styles and bibliography data must be supplied by the project.

A traditional BibTeX document needs no special texMini option:

```tex
\usepackage{natbib}
\bibliographystyle{plainnat}
\bibliography{refs}
```

```bash
texmini paper.tex
```

Explicit bibliography files are checked before compilation:

```bash
texmini paper.tex references.bib
```

## Indices, glossaries, and nomenclatures

The standard package workflows are integrated with `latexmk`: `makeidx`, `imakeidx`, `glossaries`, `glossaries-extra`, and `nomencl`. texMini installs MakeIndex, `makeglossaries`, or Xindy when the source selects them and reruns the document until the generated material is current.

```bash
texmini indexed-paper.tex
texmini glossary.tex
texmini nomenclature.tex
```

Project `latexmkrc` rules remain authoritative. This lets publisher templates replace texMini's built-in glossary and nomenclature rules when needed.

## Minted and external commands

texMini includes Pygments and can install the `minted` TeX package, but it never grants external command execution implicitly. A document using `minted` must opt in:

```bash
texmini --shell-escape paper.tex
```

Shell escape lets TeX execute commands with the permissions of the current user or container. Use it only for documents and project files you trust. Without the option, texMini stops with a focused instruction instead of silently enabling execution.

## Continuous rebuilding

Use watch mode while editing with a PDF viewer that already refreshes changed files:

```bash
texmini --watch paper.tex
```

The familiar `texmini -pvc paper.tex` spelling is equivalent. texMini performs its normal package analysis, recovery, diagnostics, and incremental `latexmk` build after project source, bibliography, class, style, configuration, script, or image dependencies change. It keeps watching after ordinary LaTeX errors so saving a fix rebuilds the PDF.

Watch mode does not open or manage a viewer. It cannot be combined with `--clean`; incremental state is part of the continuous workflow. Press Ctrl-C to stop.

## Engines and editor directives

`pdfLaTeX` is the default engine and texMini's **fully self-contained hermetic tier**: it relies solely on the managed TeX Live tree with zero host OS font or external binary dependencies. `lualatex` and `xelatex` remain supported as opt-in engines via `--engine` or editor magic comments:

```tex
% !TeX program = lualatex
```

```tex
% !TEX TS-program = xelatex
```

Precedence is explicit `--engine`, then `TEXMINI_ENGINE`, then the source directive, then pdfLaTeX. Unsupported directives produce a warning and use the configured or default engine.

## Custom build layouts

texMini honors project `latexmkrc` settings and the short or long `latexmk` forms for output directories, auxiliary directories, and job names:

```bash
texmini -outdir=build -auxdir=aux -jobname=final paper.tex
```

The corresponding long names are `-output-directory`, `-aux-directory`, and `-jobname`. Status messages, diagnostics, change detection, and cleanup use the effective layout reported by `latexmk`, including layouts configured in Perl rather than guessed from command-line text.

## SyncTeX

SyncTeX is available as an opt-in `latexmk` argument, including in watch mode:

```bash
texmini --watch -synctex=1 paper.tex
```

texMini does not enable it by default. `--clean -synctex=1` removes the generated `.synctex.gz` file while preserving the PDF and sources.

## Build cleanup

By default, successful builds retain `.aux`, `.bbl`, `.bcf`, `.fdb_latexmk`, and related state so `latexmk` can avoid unnecessary work on the next invocation.

With `--clean`, texMini removes supported bibliography, index, glossary, acronym, nomenclature, minted-cache, SyncTeX, and ordinary LaTeX auxiliary files after a successful build. It preserves sources, bibliography files, local classes and styles, images, scripts, PDFs, and unrelated files. Failed builds always retain their logs and auxiliary files for diagnosis.

## Output and diagnostics

Normal builds show short, stable progress messages and suppress successful `tlmgr`, TeX, Metafont, Biber, and `latexmk` transcripts. Warnings that affect the finished document, including unresolved references and missing characters, remain visible.

texMini provisions its managed toolchain and runs the document's declared build. It does not repair the document or attempt to diagnose the full range of LaTeX errors. The [diagnostic responsibility principle](docs/diagnostic-responsibility.md) defines this boundary and how texMini surfaces ordinary TeX failures.

Use `--verbose` to stream complete subprocess output. On failure, the default output shows the primary LaTeX error and source line when available, points to the retained log, and warns when the failed invocation created or changed the PDF.

A PDF with missing characters or unresolved citations or references is an incomplete build. texMini retains the PDF and diagnostic files, prints the content-loss warnings beside the final result, and exits with a nonzero status.

## Automation and AI agents

texMini is noninteractive and built for scripts, CI, and AI coding agents. Pass `--json` to emit a single JSON object to stdout on both success and failure (matching `texmini verify --json` and `texmini bundle --json`), with all progress chatter routed to stderr:

```bash
uvx texmini --json paper.tex
```

The JSON payload reports `ok`, `returncode`, `engine`, `tex_file`, `pdf_path`, `pdf_sha256`, `log_path`, `elapsed_seconds`, `pdf_changed`, `failure_kind`, `primary_error`, `warnings`, `host_leaks`, `lockfile`, and `receipt`. Incomplete PDFs (missing characters or unresolved citations/references) return `ok: false`, `returncode: 1`, and `failure_kind: "incomplete_pdf"`.

- **Agent Skill:** Copy or install [`skills/texmini/SKILL.md`](skills/texmini/SKILL.md) for Claude Code, Codex, Cursor, or Antigravity.
- **Format Specs:** See [`docs/specs.md`](docs/specs.md) for the exact schemas and verification rules of `texmini.lock`, receipts, bundles, snapshot manifests, and `--json` outputs.

## Why texMini

A conventional TeX installation offers broad compatibility, but asks you to install and maintain an entire distribution. [Tectonic](https://tectonic-typesetting.github.io/en-US/) offers an excellent self-contained build experience, but uses its own XeTeX-derived engine and cannot replace every traditional TeX engine and utility. TinyTeX provides the small, portable TeX Live foundation used here, while its most automatic missing-package workflow is normally accessed through R.

texMini combines conventional TeX compatibility with a disposable and portable command-line experience:

- **Use the project you already have.** Build ordinary `.tex` files with TeX Live and `latexmk`.
- **Install only what the document needs.** Automatically resolve identifiable missing TeX Live classes, packages, language support, fonts, bibliography styles, and supported build tools.
- **Keep TeX contained.** The managed runtime stays under `~/.texmini`.
- **Remove it cleanly.** Delete the managed directory; there is no system-wide installation to unwind.

## Comparison

| System | Existing LaTeX projects | Package handling | Installation and removal | Main compromise |
| --- | --- | --- | --- | --- |
| **texMini** | Builds conventional projects with pdfLaTeX, LuaLaTeX, or XeLaTeX | Automatically detects and installs needed TeX Live packages and common build tools into a private runtime | Run with `uvx`; remove `~/.texmini` to uninstall the runtime | Arbitrary project-specific executables can require additional setup |
| [Tectonic](https://tectonic-typesetting.github.io/) | Builds many projects, subject to its XeTeX-derived engine and build model | Downloads support files from a configured bundle | A single executable and a removable cache | It does not provide every engine and utility in conventional TeX Live |
| [TinyTeX with R](https://yihui.org/tinytex/) | Broad TeX Live compatibility | The R package can detect and install missing packages during compilation | A small, portable TeX Live directory | The automated workflow is coupled to R |
| **TinyTeX from the shell** | Broad TeX Live compatibility | Packages are managed directly with `tlmgr` | A small, portable TeX Live directory | Compilation and missing-package repair are manual |
| **TeX Live, MacTeX, or MiKTeX** | Broadest conventional compatibility | Large package sets or distribution-specific package management | A conventional desktop or system installation | More disk usage and distribution administration |
| [Overleaf](https://www.overleaf.com/) | Builds projects supported by its hosted TeX environment | A large package set is supplied by the service | No local TeX installation | The build environment is remote and controlled by the service |
| [Typst](https://typst.app/) | LaTeX projects must be rewritten | Uses Typst packages rather than TeX Live packages | A simple executable and package cache | It is a different document language, not a LaTeX compiler |

## Reproducibility and `texmini.lock`

The [runtime manifest](src/texmini/runtime_manifest.json) pins the TinyTeX baseline for each platform and the SHA-256 of the TeX Live package database, and supports an append-only `snapshots` registry so one current texMini transparently builds, bundles, and verifies historical `texmini.lock` files. The `tl-2026.08` snapshot hosts both on the [frozen mirror](docs/r2-mirror.md). texMini checks the database before invoking `tlmgr` and again on download, so annual TeX Live releases and signing key expiry do not change the package set. See [Artifact & Protocol Specifications](docs/specs.md) for the complete schemas.

### Project lockfiles (`texmini.lock`)

Pin a project's exact snapshot, engine, and TeX Live package revisions beside its root document:

```bash
texmini --lock paper.tex
```

On a fresh machine or in CI, reproduce the exact dependency closure in a single batched `tlmgr install` call without silent drift:

```bash
texmini --locked --reproducible paper.tex
```

- `--locked` verifies the snapshot ID, `tlpdb_sha256`, and exact package revisions, failing cleanly if the document requires an unlocked package or the runtime has drifted.
- `--reproducible` (alias `--hermetic`) sets `SOURCE_DATE_EPOCH` (the environment value, Git commit timestamp, or `0`), `FORCE_SOURCE_DATE=1`, and `TZ=UTC`. With identical inputs and a fixed epoch, pdfLaTeX can reproduce the same PDF bytes on the same platform. For different operating systems or CPUs, use the [pinned Docker command](#optional-docker). Shell escape and XeLaTeX/LuaLaTeX system fonts outside the managed runtime and project trigger warnings that become errors with `--locked`.
- Without `--locked`, existing workflows remain backwards compatible and adaptive package installation continues to work as before.

### Isolated locked builds

A `--locked` build never sees packages that other projects installed into the shared runtime. texMini composes a content-addressed TeX view from the pristine TinyTeX baseline (recorded with SHA-256 digests when the runtime is installed) plus exactly the packages in `texmini.lock`, unpacked from SHA-512-verified snapshot archives into an immutable package store. A package missing from the lock therefore fails with a lock-drift error on every machine, not only on a clean CI runner. Locked builds do not write to the shared runtime. They also remove inherited kpathsea variables such as `TEXINPUTS` and `TEXMFHOME`, so host TeX configuration cannot leak in.

Views and the store live in the runtime's state directory (`TEXMINI_STATE_DIR`, or the directory containing the TinyTeX runtime). texMini marks that directory with a `.texmini-state` file and refuses to adopt a non-empty directory it did not create. The cache commands delete only entries texMini wrote there, and never the runtime or its baseline record. Locked builds also read no user or system `latexmkrc`; texMini's own rc file and the project's `latexmkrc` are still applied. Views use symlinks, falling back to hard links and then copies where symlinks are unavailable (`TEXMINI_LINK_MODE=auto|symlink|hardlink|copy`). Views stay immutable; each view's writable runtime cache (LuaLaTeX font caches and a generated `luaotfload.conf`) lives beside them in `<state>/caches/`, and the cache commands count and remove it with the view. Without `shell_escape: true` in the lock, locked builds also reject latexmk arguments that replace the engine command (`-latexoption=`, `-pdflatex=`, `-e`, `-r`, …) and fail if the engine reports unrestricted `\write18`. Manage them with:

```bash
texmini cache info            # state directories, store size, views
texmini cache prune --days 30 # drop views unused for 30 days and unreferenced store entries
texmini cache clean           # drop all views, their runtime caches, store entries, and bundle download caches (the runtime itself is kept)
```

### Archival bundles and offline builds

`texmini bundle paper.tex` writes a small, deterministic, offline archive of the locked TeX closure. It contains `texmini.lock`, the snapshot package database pinned by `tlpdb_sha256`, and only the locked packages that the TinyTeX baseline does not provide. `--include-runtime` adds the pinned TinyTeX archive for each selected platform (`--platform KEY`, `--all-platforms`), so the bundle builds on a machine with nothing installed and no network:

```bash
texmini bundle --include-runtime --platform linux-x86_64 paper.tex -o paper-texmini-bundle.tar
texmini --locked --reproducible --bundle paper-texmini-bundle.tar paper.tex
```

Every member is checked against the project's own `texmini.lock` and texMini's pinned runtime manifest before anything is installed or compiled. A changed byte fails with an integrity error that names the member. See [Archival Bundles](docs/archival-bundles.md).

### Receipts and verification

A receipt records what a locked reproducible build read and produced: the SHA-256 of every project input (sources, generated tables, figures, bibliography, local classes), the TeX closure (snapshot, `tlpdb_sha256`, lockfile digest, package revisions), the settings that change PDF bytes (engine, `SOURCE_DATE_EPOCH`), the platform or container image, and the PDF's SHA-256. It is canonical JSON with relative paths and no timestamps, so it can be committed.

```bash
texmini --locked --reproducible --receipt paper.tex   # writes paper.receipt.json
texmini verify --json paper.tex                       # 0 verified, 1 not verified, 2 usage, 3 inconclusive
```

`texmini verify` checks the lock, every input hash, and the PDF on disk. It then rebuilds the recorded inputs in a temporary directory with the receipt's `SOURCE_DATE_EPOCH`, in the receipt's container image if it has one, and requires a byte-identical PDF. A changed input fails before the rebuild and names the file. verify never writes inside the project. It treats the receipt as untrusted: paths that leave the project and latexmk arguments other than `-jobname` are rejected (exit 2), and recorded fields are cross-checked against the rebuild. CI must treat every nonzero exit, including 3 (inconclusive), as failure. Note that building or verifying a repository natively executes its `latexmkrc` (Perl); for third-party repositories use a `--container` receipt with `--bundle` or `--offline` (no network). The [reproducible paper example](examples/reproducible-paper) runs the full chain, from raw data through a locked Python analysis and a hashed ledger to a verified PDF. [Receipts, verification, and CI](docs/ci-verification.md) covers the receipt format, the verify contract, and a GitHub Actions template.

### Self-hosting an immutable Cloudflare R2 mirror

You can freeze a TeX Live `tlnet` snapshot (and optional TinyTeX baseline assets) to Cloudflare R2 or any S3-compatible bucket—for example under `https://tmnet.alexmiller.phd`—using [`scripts/sync_tlnet_snapshot.py`](scripts/sync_tlnet_snapshot.py). See [Hosting an Immutable TeX Live Snapshot on Cloudflare R2](docs/r2-mirror.md) for the bucket layout and sync command, or point any build at your mirror with `TEXMINI_REPOSITORY`.

## Optional Docker

Containers are an opt-in verification layer, never a prerequisite. `--container` runs the same build inside a digest-pinned Linux image with Docker, Podman, or (from 0.7.2, on macOS 26 and later) Apple's `container`, so pdfLaTeX output can be byte-identical across macOS, Linux, Windows, and CPUs:

```bash
# Once: record the image in texmini.lock. Each GitHub Release (0.7.1 and later)
# attaches texmini-image.txt: ghcr.io/alexmill/texmini@sha256:<digest>.
gh release download v0.8.0 --repo alexmill/texMini --pattern texmini-image.txt
texmini --lock --container --container-image "$(cat texmini-image.txt)" paper.tex

# Every build afterwards, on any host:
texmini --locked --reproducible --container paper.tex
```

`--locked --container` runs only the image pinned in `texmini.lock` (default platform `linux/amd64`) and rejects mutable tags. Use the `texmini-image.txt` from the release matching your texMini version; the release workflow writes it from the digest of the image it just pushed, and a release is not published without it. The project's git toplevel is mounted at `/work`, files are written as the invoking user, and `SOURCE_DATE_EPOCH` is resolved on the host. `--bundle PATH` mounts the bundle read-only and disables the container's network. The engine is not recorded: the image digest and platform identify the build, and in testing the PDF was byte-identical across Docker, Podman, and Apple's `container`. On Windows, run texMini inside WSL2. See [Container builds](docs/containers.md) for state, engines, Windows, and limits.

You can also run the published image directly:

```bash
docker run --rm -v texmini-runtime:/opt/TinyTeX -v "${PWD}:/work" ghcr.io/alexmill/texmini:latest paper.tex
```

The image uses the same pinned provisioning path as native texMini. The named volume preserves adaptively installed packages across runs; omit it for a disposable runtime or remove it with `docker volume rm texmini-runtime`.

## Compatibility and limitations

texMini targets ordinary projects that build with real TeX Live, `latexmk`, and pdfLaTeX, LuaLaTeX, or XeLaTeX. It can plausibly replace the compilation part of an Overleaf workflow, but it is not a collaborative editor or document-hosting service.

- Native runtime installation supports macOS Apple Silicon and x86-64, Linux glibc x86-64 and ARM64, Linux musl x86-64, and Windows x86-64.
- macOS and Linux require host Perl. Windows uses the infrastructure Perl contained in the official TinyTeX bundle.
- Windows ARM64 and platforms outside the supported matrix are not supported natively.
- DVI/PostScript output, plain TeX, pLaTeX/upLaTeX, and ConTeXt are outside texMini's supported build model.
- System-font projects depend on fonts installed on the host or in the container; texMini does not provision arbitrary operating-system fonts.
- Arbitrary project-specific executables and scripts may require additional setup. Shell escape is always opt-in.
- The managed native runtime grows as packages are installed and is shared by unlocked builds. `--locked` builds use isolated per-lockfile views instead.

## Environment

- `TEXMINI_ENGINE`: default engine; defaults to `pdflatex`.
- `TEXMINI_CLEAN=true`: remove supported auxiliary files after successful builds.
- `TEXMINI_AUTO_INSTALL=false`: disable document-driven package installation.
- `TEXMINI_REPRODUCIBLE=true`: enable deterministic PDF timestamps and host-leak checks.
- `TEXMINI_REPOSITORY`: override the pinned TeX Live `tlnet` repository URL (HTTPS).
- `TEXMINI_TINYTEX_ROOT`: managed TinyTeX directory; defaults to `~/.texmini/runtimes/<snapshot_id>/TinyTeX`.
- `TEXMINI_PACKAGE_MAP`: package mapping cache; defaults to `~/.texmini/runtimes/<snapshot_id>/package-map.json`.
- `TEXMINI_STATE_DIR`: writable directory for locked-build views and the package store; defaults to the directory containing the TinyTeX runtime.
- `TEXMINI_OFFLINE=1`: refuse every texMini download (set automatically by `--offline` and `--bundle`).
- `TEXMINI_LINK_MODE`: how views link files: `auto` (default), `symlink`, `hardlink`, or `copy`.
- `TEXMINI_CONTAINER_ENGINE`: `docker`, `podman`, or `container` (Apple's, macOS only; from 0.7.2), or a path to one, for `--container`; defaults to the first found of docker, podman, then container.
- `TEXMINI_CONTAINER_STATE`: keep `--container` locked-build state in a named volume or absolute host directory instead of discarding it (`ephemeral`, the default).

## Examples

### Reproducible paper

The [reproducible paper example](examples/reproducible-paper) is the reference for the tracked-ledger model. A locked Python analysis writes every reported number, table, and figure, plus a `pubdata.toml` ledger of their hashes. `paper.tex` contains no typed results. The committed receipt lets `texmini verify` and the [CI template](examples/reproducible-paper/verify-paper.yml) reproduce the PDF byte for byte. See [Receipts, verification, and CI](docs/ci-verification.md).

### Regression table

A self-contained [regression example](examples/regression-table) keeps synthetic data, model code, a generated [Stargazer](https://github.com/StatsReporting/stargazer) LaTeX table, the document source, and its compiled PDF together. texMini compiles the document after the Python script writes the table.

![Regression table in a PDF compiled by texMini](docs/images/regression-table.png)

See [Regression tables](docs/regression-tables.md) for the build commands and file layout.

### Matplotlib

These previews come from LaTeX PDFs compiled by texMini using two Matplotlib export formats.

**PDF export:** Include a Matplotlib PDF in a document with `\includegraphics`.

![Matplotlib PDF plot included in a texMini document](docs/images/loss-surface.png)

**PGF export:** Let LaTeX render a Matplotlib PGF figure with `\input`.

![Matplotlib PGF plot rendered in a texMini document](docs/images/causal-attention-pgf.png)

See [Using Matplotlib](docs/matplotlib.md) for the commands and source files behind both examples.

## Development

Project direction, architectural priorities, and non-goals are defined in [Guiding Principles](docs/guiding-principles.md). Changes to automatic recovery and error reporting must follow the [diagnostic responsibility principle](docs/diagnostic-responsibility.md).

Run texMini from the source tree:

```bash
uv run texmini paper.tex
```

Run the test suite and validate the distributions:

```bash
uv run --group benchmark python -m unittest discover -s tests -v
uv build --sdist --wheel
uvx --from twine==6.2.0 twine check dist/*
```

Keep reusable test inputs in `tests/fixtures/`. Put personal papers and local-only
test projects in the ignored `tests/local/` or `local/` directories, and generated
demos in `output/`. Generated LaTeX build files and new benchmark results are
ignored; benchmark measurements are excluded from source distributions.

The [before/after performance report](docs/performance-report.md) separates
texMini-owned overhead from TeX Live and network time. Reproducible methodology,
and thresholds are in [`benchmarks`](benchmarks); raw results stay local. The
[architecture decision](docs/architecture/0001-optimize-python-orchestrator.md)
explains why an optimized universal Python wheel beat Rust, Go, rewrite, and
hybrid alternatives for this workload.
