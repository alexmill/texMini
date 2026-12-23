# texMini

**Real TeX Live without distribution management—fast, reproducible LaTeX for humans and AI agents.**

Install [uv](https://docs.astral.sh/uv/) (or Homebrew via `brew install alexmill/tap/texmini`), open any LaTeX project, and run:

```bash
uvx texmini paper.tex
```

texMini verifies a private, snapshot-scoped TinyTeX runtime against a frozen TeX Live snapshot (`tlpdb_sha256`), automatically installs missing TeX Live packages, and compiles with managed `latexmk`. It preserves ordinary LaTeX projects and incremental build state without touching any system TeX installation.

```bash
uvx texmini --watch paper.tex
uvx texmini --engine lualatex paper.tex
uvx texmini --json paper.tex
uvx texmini --shell-escape minted-paper.tex
```

Supports `pdfLaTeX` (hermetic default), `LuaLaTeX`, `XeLaTeX`, BibTeX, Biber, indices, glossaries, nomenclatures, `minted`, Beamer, multi-chapter projects, `latexmkrc`, custom output layouts, SyncTeX, cleanup, structured `--json` compilation output, and watch mode. Use `uv tool install texmini` for a persistent command.

Supported native platforms: macOS (Apple Silicon and x86-64), Linux glibc (x86-64 and ARM64), Linux musl (x86-64), and Windows (x86-64). macOS and Linux require host Perl.

## Reproducible builds, verification, and archival bundles

texMini 0.8.2 pins frozen TeX Live snapshots (`tlpdb_sha256` and per-platform runtime SHA-256s) with multi-snapshot compatibility and verified mirror failover so newer releases continue to build and verify historical `texmini.lock` files.

```bash
uvx texmini --lock paper.tex
uvx texmini --locked --reproducible --receipt paper.tex
uvx texmini verify --json paper.tex
uvx texmini bundle --include-runtime paper.tex
```

- `--locked` composes an isolated TeX view holding only the pristine baseline plus the exact locked package revisions (fetched in parallel and SHA-512-verified).
- `--reproducible` fixes timestamps (`SOURCE_DATE_EPOCH`, `FORCE_SOURCE_DATE=1`, `TZ=UTC`) and rejects host-environment leaks (OS system fonts, `--shell-escape`).
- `--receipt` + `texmini verify` check input hashes and byte-identical PDF reproduction.
- `--bundle` builds and verifies completely offline from a verified archival bundle.
- `--container` runs the same build in a [digest-pinned Linux image](https://github.com/alexmill/texMini#optional-docker) with Docker, Podman, or Apple `container` for cross-OS / cross-CPU byte-identity.

See the [complete documentation, specs, and agent skill](https://github.com/alexmill/texMini#readme).
