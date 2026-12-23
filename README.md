# texMini

**Real TeX Live without distribution management—fast, reproducible LaTeX for humans and AI agents.**

Compile any existing LaTeX paper, thesis, or slide deck with one command. No 5 GB distribution installer, no Overleaf lock-in, no markup rewrite, and no silent package drift.

- **Zero-install real TeX Live:** Compile ordinary `pdfLaTeX`, `LuaLaTeX`, or `XeLaTeX` projects (BibTeX/Biber, `latexmkrc`, indices, glossaries, Beamer) using a private, snapshot-scoped runtime under `~/.texmini`.
- **Frozen snapshots & isolated lockfiles:** Default packages come from a SHA-256-pinned immutable TeX Live snapshot (`tl-2026.08`), not a rolling CTAN mirror. Pin exact revisions in `texmini.lock`, compile in isolated views (`--locked --reproducible`), write verifiable receipts (`--receipt`, `texmini verify`), and export air-gapped archives (`texmini bundle`).
- **Built for AI agents & CI:** `--json` emits a single parseable JSON object on every exit path, incomplete PDFs (missing glyphs or unresolved citations) fail loudly, and [`skills/texmini/SKILL.md`](skills/texmini/SKILL.md) plus a [10-line GitHub Actions workflow](docs/ci-verification.md#quick-start-10-line-github-actions-workflow) drop straight in.
- **Native speed, optional containers:** Stay native for daily writing; add `--container` (Docker, Podman, or Apple `container`) with digest-pinned Linux images whenever you need cross-OS / cross-CPU byte-identity.

## Install

| Method | Command | Best for |
| --- | --- | --- |
| **One-shot (`uvx`)** | `uvx texmini paper.tex` | Zero-install runs in CI, scripts, and AI agent sandboxes |
| **Persistent (`uv`)** | `uv tool install texmini` | Everyday local LaTeX authoring |
| **Homebrew** *(tap)* | `brew install alexmill/tap/texmini` | macOS & Linux users outside Python/`uv` ([setup](docs/homebrew.md)) |
| **Container** | `docker run --rm -v "${PWD}:/work" ghcr.io/alexmill/texmini:latest paper.tex` | Self-contained Linux environment or cross-OS byte-identity |

### First-run footprint & uninstall

| Item | Details |
| --- | --- |
| **Prerequisites** | macOS (ARM64/x86-64) & Linux (glibc/musl): host Perl (usually preinstalled). Windows x86-64: none (TinyTeX bundles Perl). |
| **Initial download** | 53–74 MB compressed TinyTeX baseline (`tl-2026.08`) + 2.1 MB snapshot database + on-demand packages. |
| **Disk footprint** | ~300–350 MB unpacked under `~/.texmini`; grows with installed packages and isolated views (`texmini cache info` / `clean`). |
| **Network access** | Needed only to fetch uncached runtimes or packages; zero network under `--offline` or `--bundle`. |
| **Uninstall** | Remove runtime data: `rm -rf ~/.texmini`. Remove CLI: `uv tool uninstall texmini` or `brew uninstall texmini`. |

## Quick start

```bash
# 1. Compile any paper (filename is optional if one top-level .tex exists)
texmini paper.tex
texmini --watch paper.tex                              # rebuild on save (no viewer hijacking)

# 2. Lock, verify, and archive a paper
texmini --lock paper.tex                               # write texmini.lock
texmini --locked --reproducible --receipt paper.tex    # isolated view + paper.receipt.json
texmini verify paper.tex                               # verify inputs & byte-identical PDF
texmini bundle --include-runtime paper.tex             # air-gapped offline archive

# 3. AI agents & CI
texmini --json paper.tex                               # single JSON object on stdout
texmini verify --json paper.tex                        # 0 verified, 1 mismatch, 2 error, 3 inconclusive
```

> **Trust boundary (untrusted repositories):** Native builds and `texmini verify` execute project `latexmkrc` files (arbitrary Perl) with your user's permissions; build reproducibility is not execution isolation. For untrusted third-party papers, work in a disposable checkout without credentials and run inside a pinned container with networking disabled:
> `texmini --container --locked --reproducible --bundle paper-texmini-bundle.tar paper.tex` (or `--offline`).

### Documentation map

| Guide | What it covers |
| --- | --- |
| [Receipts, verification & CI](docs/ci-verification.md) | 10-line GitHub Actions workflow, `--receipt`, `texmini verify`, verification contract |
| [Archival bundles](docs/archival-bundles.md) | `texmini bundle`, `--offline`, air-gapped `--bundle` verification & trust chain |
| [Container builds](docs/containers.md) | `--container` with Docker, Podman, and Apple `container` (`@sha256` pinning) |
| [Artifact & protocol specs](docs/specs.md) | Reference schemas for `texmini.lock`, receipts, bundles, manifests, and `--json` |
| [Homebrew distribution](docs/homebrew.md) | Formula generation, pinned dependencies, and tap release workflow |
| [Self-hosted R2 mirror](docs/r2-mirror.md) | Freezing TeX Live snapshots to Cloudflare R2 / S3 with `sync_tlnet_snapshot.py` |
| [Agent skill (`SKILL.md`)](skills/texmini/SKILL.md) | Drop-in skill for Claude Code, Codex, Cursor, and Antigravity |
| [Guiding principles](docs/guiding-principles.md) & [Diagnostic boundary](docs/diagnostic-responsibility.md) | Narrow-waist architecture and what texMini will (and will never) touch automatically |

## How it works

```text
paper.tex  ──▶  texmini  ──▶  verify pinned snapshot + auto-install missing pkgs  ──▶  paper.pdf
```

1. **Snapshot-scoped private runtime:** texMini installs a SHA-256-verified [TinyTeX](https://yihui.org/tinytex/) baseline under `~/.texmini/runtimes/<snapshot_id>/TinyTeX` and verifies the pinned TeX Live package database (`tlpdb_sha256`) before resolving packages. System TeX installations are never touched, and runtimes never drift across releases.
2. **Static scan + adaptive recovery:** texMini scans local `.tex`/`.cls`/`.sty` inputs for needed packages and tools, compiles with managed `latexmk` (`-cd` keeps sibling files, bibliographies, and outputs beside the source), and on missing-file errors resolves packages directly from the verified snapshot database and retries (up to a 20-round safety ceiling).
3. **Automatic resolution covers:** TeX Live classes and packages, Babel language definitions/aliases, TeX fonts (including on-demand CM-Super when missing scalable metrics are established), and standard build tools (`bibtex`, `biber`, `makeindex`, `makeglossaries`, `xindy`).
4. **Strict diagnostic boundary:** Automatic recovery never edits your document, switches engines, installs OS fonts or external binaries, or enables `--shell-escape`. When a failure is a document error or an ambiguous/project-local missing file, texMini stops and reports the primary error, source line, and retained log. A PDF with missing characters or unresolved citations/references exits nonzero (`incomplete_pdf`) while keeping the PDF and logs for inspection.

See [Diagnostic Responsibility](docs/diagnostic-responsibility.md) for the exact contract.

## Engines, options, and workflows

`pdfLaTeX` is the default engine and texMini's **fully self-contained hermetic tier** (zero host OS font or external binary dependencies). `lualatex` and `xelatex` are supported via `--engine`, `TEXMINI_ENGINE`, or editor directives (`% !TeX program = lualatex` / `% !TEX TS-program = xelatex`; precedence: `--engine` > `TEXMINI_ENGINE` > directive > `pdflatex`).

```text
texmini [install-tinytex | cache | bundle | verify] [--engine pdflatex|lualatex|xelatex] [OPTIONS] [document.tex] [refs.bib ...]
```

Key flags (unknown flags pass through to managed `latexmk`, including `-outdir`, `-auxdir`, `-jobname`, and `-synctex=1`; viewer-launching options are rejected):

- `--lock` — write or update `texmini.lock` beside the root `.tex` file after a successful build.
- `--locked` — compile in an isolated TeX view built strictly from the pristine baseline + locked packages; fails on drift.
- `--reproducible` (`--hermetic`) — fix `SOURCE_DATE_EPOCH` (env, git commit timestamp, or `0`), `FORCE_SOURCE_DATE=1`, `TZ=UTC`; reject host leaks (`--shell-escape` or OS fonts outside the runtime/project) when combined with `--locked`.
- `--receipt[=PATH]` — with `--locked --reproducible`, write a canonical build receipt beside the document.
- `--offline` / `--bundle PATH` — with `--locked`, forbid all network downloads or source the runtime and packages strictly from a verified archival bundle.
- `--container` — run inside a digest-pinned Linux image (`--container-image`, `--container-platform`).
- `--json` — emit one structured JSON object to stdout on both success and failure (all progress and `--verbose` logs go to stderr).
- `--watch` (`-pvc`) — rebuild on file changes without hijacking your PDF viewer (incompatible with `--clean`).
- `--shell-escape` (`-shell-escape`) — opt-in external command execution (e.g. `minted`; Pygments is bundled, execution is never granted implicitly).
- `--clean` — remove supported auxiliary files (including `.synctex.gz` when `-synctex=1` was used) after a successful build; failed builds always keep logs and aux files.
- `--no-install` — disable adaptive package installation.
- `--verbose` — stream complete subprocess output.

**Supported TeX workflows:** BibTeX (`natbib`, `\bibliography`) and BibLaTeX/Biber are detected automatically; `makeidx`, `imakeidx`, `glossaries`, `glossaries-extra`, and `nomencl` are wired into `latexmk`; project `latexmkrc` files remain authoritative for custom rules and directory layouts. Pre-warm the runtime without compiling via `texmini install-tinytex`.

## Reproducibility, isolation, bundles, and receipts

Every build starts from [`src/texmini/runtime_manifest.json`](src/texmini/runtime_manifest.json), which pins per-platform TinyTeX SHA-256s and the frozen snapshot's `tlpdb_sha256` (hosted on an immutable [R2 mirror](docs/r2-mirror.md) and overridable via `TEXMINI_REPOSITORY`). The manifest supports an append-only `snapshots` registry so one current texMini continues to build, bundle, and verify historical `texmini.lock` files.

- **Isolated locked views (`--locked`):** Composes a content-addressed TeX view from the SHA-256-recorded TinyTeX baseline plus **only** the SHA-512-verified packages in `texmini.lock`. Packages installed by other projects in the shared runtime are invisible, inherited `TEXINPUTS`/`TEXMFHOME` variables and user `latexmkrc` files are stripped, and unrestricted `\write18` is rejected unless `shell_escape: true` is locked. Manage cached views and package stores with `texmini cache info`, `texmini cache prune --days 30`, and `texmini cache clean`.
- **Archival bundles (`texmini bundle`):** Exports `texmini.lock`, the verified snapshot database, non-baseline package `.tar.xz` archives, and optionally (`--include-runtime`) pinned TinyTeX archives into one deterministic `ustar` archive that builds completely offline with `--bundle`. See [Archival Bundles](docs/archival-bundles.md).
- **Receipts & verification (`--receipt`, `texmini verify`):** Records SHA-256 digests of every input file (from `.fls` and `.fdb_latexmk`), the lockfile, `SOURCE_DATE_EPOCH`, platform/container metadata, and `pdf_sha256`. `texmini verify` validates inputs without touching the project, rebuilds in a clean temp directory, and asserts byte-identical PDF output. See [Receipts, verification & CI](docs/ci-verification.md) and [Artifact & Protocol Specs](docs/specs.md).

## Optional Docker

Containers are an opt-in escalation for cross-OS and cross-CPU byte-identity, never a prerequisite. `--container` drives Docker, Podman, or Apple's `container` (macOS 26+):

```bash
# Once: pin the release image digest in texmini.lock (attached to every GitHub Release)
gh release download v0.8.1 --repo alexmill/texMini --pattern texmini-image.txt
texmini --lock --container --container-image "$(cat texmini-image.txt)" paper.tex

# Every subsequent build or verification, on any OS:
texmini --locked --reproducible --container paper.tex
texmini verify paper.tex
```

`--locked --container` enforces the pinned `@sha256` digest and platform (`linux/amd64` default), mounts the project root at `/work`, writes files as the invoking user, and with `--bundle` disables container networking (`--network none`). See [Container Builds](docs/containers.md) for engines, state persistence, Windows/WSL2, and image provenance attestation.

## Tradeoffs and comparison

Choosing real TeX Live comes with deliberate tradeoffs: unlike single-binary tools ([Tectonic](https://tectonic-typesetting.github.io/), [Typst](https://typst.app/)), texMini runs on Python + host Perl (macOS/Linux) + TinyTeX/TeX Live, and an unlocked cold-start build on a complex template may take a few compile-install-retry rounds to discover transitive packages (locked builds pre-fetch verified archives in parallel in one shot). In exchange, you keep **100% compatibility with existing LaTeX journals, publisher classes, BibLaTeX/Biber, `latexmkrc`, and all three standard engines**.

| System | Existing LaTeX projects | Reproducibility & package model | Main tradeoff |
| --- | --- | --- | --- |
| **texMini** | Full `pdfLaTeX`, `LuaLaTeX`, `XeLaTeX` + `latexmk` | Frozen TeX Live snapshots, `texmini.lock`, isolated views, offline bundles, receipts, optional `--container` | Layered runtime (Python + Perl + TinyTeX); not a single native binary |
| **[TinyTeX](https://yihui.org/tinytex/)** | Broad TeX Live compatibility | Small portable TeX Live tree; rolling CTAN via `tlmgr` | Auto-install loop is coupled to R (manual `tlmgr` from shell); no lockfiles, isolated views, or receipts |
| **Tectonic** | Broad, within its XeTeX-derived engine | Single native binary + versioned bundles | Cannot run `pdfLaTeX`/`LuaLaTeX`, Biber, or arbitrary `latexmkrc` pipelines |
| **TeX Live / MacTeX** | Broadest conventional compatibility | Full distribution install + manual `tlmgr` | Multi-GB footprint and rolling system-wide state |
| **Overleaf** | Hosted TeX Live environments | Managed remotely | Remote vendor lock-in; awkward for git/CI/local agents |
| **Typst** | Requires rewriting documents | Single fast binary + Typst packages | Different markup language, not LaTeX |

**Out of scope:** DVI/PostScript output, plain TeX, pLaTeX/upLaTeX, ConTeXt, Windows ARM64 native installs, provisioning host OS fonts, and collaborative web editing.

## Environment

| Variable | Effect |
| --- | --- |
| `TEXMINI_ENGINE` | Default engine (`pdflatex`, `lualatex`, `xelatex`; default `pdflatex`) |
| `TEXMINI_CLEAN=true` | Clean supported auxiliary files after successful builds |
| `TEXMINI_AUTO_INSTALL=false` | Disable adaptive package installation |
| `TEXMINI_REPRODUCIBLE=true` | Enable deterministic PDF timestamps and host-leak checks |
| `TEXMINI_REPOSITORY` | Override the pinned TeX Live `tlnet` repository URL (HTTPS) |
| `TEXMINI_FALLBACK_REPOSITORIES` | Comma-separated fallback HTTPS mirror URLs (verified against the same digests) |
| `TEXMINI_DOWNLOAD_CONCURRENCY` | Parallel archive fetch workers for locked views & bundles (default `6`, max `16`) |
| `TEXMINI_TINYTEX_ROOT` / `TEXMINI_PACKAGE_MAP` | Override runtime or package-map path (default `~/.texmini/runtimes/<snapshot_id>/...`) |
| `TEXMINI_STATE_DIR` | Override directory for locked views, caches, and package store |
| `TEXMINI_OFFLINE=1` | Refuse every network download (set automatically by `--offline` and `--bundle`) |
| `TEXMINI_LINK_MODE` | Isolated view linking strategy: `auto` (default), `symlink`, `hardlink`, or `copy` |
| `TEXMINI_CONTAINER_ENGINE` | `docker`, `podman`, `container`, or executable path for `--container` |
| `TEXMINI_CONTAINER_STATE` | Persist container locked-build state in a volume or host path (default `ephemeral`) |

## Examples

- **Integration with a Python analysis pipeline ([`examples/reproducible-paper`](examples/reproducible-paper)):** Demonstrates how texMini's narrow waist (`texmini.lock`, `--receipt`, `texmini verify`) composes cleanly with an external data-analysis script and CI workflow ([`verify-paper.yml`](examples/reproducible-paper/verify-paper.yml)) without texMini owning the analysis layer.
- **Regression tables ([`examples/regression-table`](examples/regression-table)):** Compiles a document including a Stargazer LaTeX table ([guide](docs/regression-tables.md)).
- **Matplotlib figures ([`examples/matplotlib`](examples/matplotlib)):** PDF (`\includegraphics`) and native PGF (`\input`) plotting workflows ([guide](docs/matplotlib.md)).

## Development

Direction and non-goals live in [Guiding Principles](docs/guiding-principles.md); recovery boundaries live in [Diagnostic Responsibility](docs/diagnostic-responsibility.md).

```bash
uv run texmini paper.tex                                              # run from source
uv run --group benchmark python -m unittest discover -s tests -v      # offline unit suite
uv build --sdist --wheel && uvx --from twine==6.2.0 twine check dist/*
```

See [Performance Report](docs/performance-report.md) and [ADR 0001](docs/architecture/0001-optimize-python-orchestrator.md) for benchmark methodology and architecture notes.
