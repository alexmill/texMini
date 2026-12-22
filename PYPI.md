# texMini

**LaTeX that just works, without managing a full TeX installation.**

Install [uv](https://docs.astral.sh/uv/), open a LaTeX project, and run:

```bash
uvx texmini paper.tex
```

texMini verifies a private TinyTeX runtime, discovers and installs missing TeX
Live packages, then builds with managed `latexmk`. It preserves ordinary LaTeX
projects and incremental state while avoiding a system TeX installation.

```bash
uvx texmini --watch paper.tex
uvx texmini --engine xelatex paper.tex
uvx texmini --shell-escape minted-paper.tex
```

pdfLaTeX, LuaLaTeX, XeLaTeX, BibTeX, Biber, indices, glossaries,
nomenclatures, minted, Beamer, multifile projects, `latexmkrc`, custom output
layouts, SyncTeX, cleanup, diagnostics, and watch mode remain supported. Use
`uv tool install texmini` for a persistent command.

Supported runtimes: macOS Apple Silicon/x86-64, Linux glibc x86-64/ARM64,
Linux musl x86-64, and Windows x86-64. macOS and Linux need Perl.

## Reproducing a build

texMini 0.7.1 uses a frozen TeX Live 2026 repository and verifies the package
database and TinyTeX downloads against pinned SHA-256 digests. Create a
lockfile beside your document and commit it with the sources.

```bash
uvx --from texmini==0.7.1 texmini --lock paper.tex
uvx --from texmini==0.7.1 texmini --locked --reproducible paper.tex
```

The second command builds in an isolated TeX tree holding exactly the locked
package revisions and fixes the build time. Add `--receipt` to record a build
receipt that `texmini verify paper.tex` later checks byte for byte. For
identical pdfLaTeX output across operating systems, use the same
[digest-pinned Linux/amd64 image](https://github.com/alexmill/texMini#optional-docker),
source bytes, and `SOURCE_DATE_EPOCH`, with Docker, Podman, or Apple's
`container`. Shell escape remains opt-in.

See the [complete documentation and safety model](https://github.com/alexmill/texMini#readme).
