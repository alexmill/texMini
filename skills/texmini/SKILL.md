---
name: texmini
description: Compile, lock, bundle, and verify LaTeX documents reliably with texMini (`uvx texmini`) using structured `--json` output, isolated locked builds, build receipts, and digest-pinned containers. Use whenever compiling `.tex` files, debugging LaTeX builds, pinning `texmini.lock`, verifying PDFs, or creating offline archival bundles.
---

# Using `texMini` as an Agent

`texMini` compiles ordinary LaTeX projects (`pdfLaTeX`, `LuaLaTeX`, `XeLaTeX`, BibTeX/Biber, `latexmkrc`, indices, glossaries, nomenclatures) with a private managed TinyTeX runtime and frozen TeX Live snapshots.

## Non-Negotiable Rules

1. **Never edit `.tex` to hack around missing TeX Live packages.** Let `texMini` provision missing TeX Live packages automatically in unlocked mode, or re-run `texmini --lock` when a locked project adds a package. Edit `.tex` only for genuine authoring errors (syntax, undefined macros, broken citations/labels, missing project files).
2. **Always pass `--json` when invoking `texMini` programmatically.** Stdout is guaranteed to be a single valid JSON object on every exit path; all progress and `--verbose` transcripts go to stderr.
3. **Never treat a nonzero exit as success just because a PDF exists.** When `failure_kind == "incomplete_pdf"` (exit code `1`), TeX produced a PDF with missing characters or unresolved citations/references. Fix the underlying document issue and recompile until `ok == true` and `returncode == 0`.
4. **Keep `pdfLaTeX` as the hermetic default.** Only pass `--engine lualatex` or `--engine xelatex` when required by the document. For hermetic XeLaTeX/LuaLaTeX builds, bundle `.otf`/`.ttf` fonts inside the repo (`Path = ./fonts/`) so `--reproducible --locked` passes with zero `host_leaks`.
5. **Never pass `--shell-escape` unless the user explicitly approves it** (e.g., for `minted`). Under `--locked --reproducible`, `--shell-escape` is rejected as a `hermetic_violation`.
6. **Never hand-edit `texmini.lock` or `*.receipt.json`.** Regenerate them with `--lock` and `--locked --reproducible --receipt`.
7. **Isolate untrusted third-party repositories.** Native builds and `texmini verify` execute project `latexmkrc` (arbitrary Perl) with host permissions. For untrusted repositories (e.g., third-party arXiv or PR submissions), compile and verify in a disposable checkout without credentials using `--container` plus `--bundle` or `--offline` (which runs the container with `--network none`).

## Quick Reference Commands

```bash
# 1. Everyday compile (no prior install needed)
uvx texmini --json paper.tex

# 2. Explicit engine (lualatex / xelatex)
uvx texmini --json --engine lualatex paper.tex

# 3. Lock exact snapshot, engine, and TeX Live package revisions
uvx texmini --json --lock paper.tex

# 4. Isolated deterministic build + verifiable build receipt
uvx texmini --json --locked --reproducible --receipt paper.tex

# 5. Verify lockfile, every input hash, and byte-identical PDF reproduction
uvx texmini verify --json paper.tex

# 6. Export and verify an air-gapped offline archival bundle
uvx texmini bundle --include-runtime --json paper.tex
uvx texmini verify --json --bundle paper-texmini-bundle.tar paper.tex

# 7. Cross-OS / cross-CPU byte-identical container build (Docker / Podman / Apple container)
uvx texmini --json --locked --reproducible --container --receipt paper.tex
```

## Parsing `--json` Output

Parse `stdout` directly with `json.loads`. Every compile exit path emits:

```json
{
  "schema_version": 1,
  "ok": true,
  "returncode": 0,
  "engine": "pdflatex",
  "tex_file": "paper.tex",
  "pdf_path": "paper.pdf",
  "pdf_sha256": "<64-hex or null>",
  "log_path": "paper.log",
  "elapsed_seconds": 0.42,
  "pdf_changed": true,
  "failure_kind": null,
  "primary_error": null,
  "warnings": [],
  "host_leaks": [],
  "lockfile": null,
  "receipt": null
}
```

### Decision Table on Failure (`ok == false`)

Every failed `texmini --json` and `texmini bundle --json` invocation sets `ok: false` and a non-null `failure_kind`:

| `failure_kind` | Meaning & Next Action |
| --- | --- |
| `"ordinary"` | Real LaTeX authoring error. Read `primary_error` (`file`, `line`, `message`) and inspect `log_path` before editing `.tex`. |
| `"incomplete_pdf"` | PDF was written (`pdf_path`, `pdf_sha256`), but `warnings` lists missing characters or unresolved citations/references. Fix citations/labels/glyphs and recompile. |
| `"lock_drift"` | Missing/malformed `texmini.lock` or document needs a package/tool not in `texmini.lock`. Run `uvx texmini --json --lock <doc>` to update the lockfile—do **not** remove `\usepackage{...}` from `.tex`. |
| `"hermetic_violation"` | Read `host_leaks` (OS font outside managed runtime/project, or `--shell-escape`). Bundle the font in `./fonts/` or use a TeX Live font. |
| `"invalid_arguments"` | Bad CLI flags or incompatible option combination. Fix the invocation and retry. |
| `"missing_project_file"` | Specified `.tex`, `.bib`, or `--bundle` path does not exist (or `.tex` auto-detection was ambiguous). Pass the exact existing path. |
| `"download_failed"` | Network transport or HTTP failure fetching from the snapshot mirror(s). Retry or pass `--bundle <path>` / `TEXMINI_FALLBACK_REPOSITORIES`. |
| `"unmapped"` | Missing project-local file (`.tex`, `.sty`, `.cls`, `.bib`) or non-TeX-Live file. Check for a missing or misspelled local file. |
| `"disabled"` | `--no-install` or `--offline` blocked fetching a missing runtime/package. Run online or pass `--bundle <path>`. |
| `"integrity"` | Digest mismatch on a downloaded artifact or bundle member. Re-create the bundle from a trusted build; never bypass. |
| `"container_unavailable"` / `"container_platform"` | Container engine missing/stopped or ignored `--platform`. Start Docker/Podman/Apple `container` or report to the user. |
| `"runtime_error"` | Unexpected orchestration/runtime failure. Inspect `primary_error` / `message` and `log_path`. |

## Verification Contract (`texmini verify --json`)

| Exit code | `status` | Action |
| --- | --- | --- |
| `0` | `"verified"` | Lock, every recorded input, and rebuilt PDF SHA-256 match byte for byte. |
| `1` | `"mismatch"` / `"rebuild_failed"` | Input, lock, or PDF drifted, or rebuild failed. Inspect `mismatches` and `checks`. |
| `2` | `"error"` | Usage error or missing/invalid receipt. |
| `3` | `"platform_mismatch"` | Inconclusive (different OS/CPU or unavailable container engine). Treat every nonzero exit as failure in CI; use `--container` receipts for cross-platform verification. |
