# Guiding Principles

This document defines the north star, core principles, and explicit non-goals that govern `texMini`'s architecture, feature priorities, and long-term direction.

## North Star

**Self-contained, end-to-end verifiable scientific documents.**

A scientific paper should not depend on institutional SaaS, fragile local setups, or human memory of what was installed the week it was written. The long-term goal is that a scientific project—its data, analysis code, tracked intermediate outputs (numbers, tables, figures), `.tex` source, and exact environment closures (`uv.lock` + `texmini.lock`)—is a **plain, readable, content-addressed research bundle** whose published PDF is a deterministic, cryptographically verifiable view.

In a world where frontier AI agents make generating plausible scientific prose and tables nearly free, **unambiguous computational verification and recorded provenance become the scarce foundation of scientific trust.**

---

## Core Principles

### 1. Real TeX Live without distribution management
Compile ordinary LaTeX projects (`pdfLaTeX`, `LuaLaTeX`, `XeLaTeX`, BibTeX/Biber, `latexmkrc`, indices, glossaries) with no new markup language or project rewrite. Provision only the packages a document needs into a private, easily removable runtime, so researchers and agents leaving Overleaf for local Git repos get zero-friction LaTeX out of the box.

### 2. Zero-ambiguity reproducibility over ad-hoc repair
Even a super-intelligent agent debugging a broken replication package introduces silent patches—making it impossible to distinguish environment drift from a scientific error or transcription mistake. `texMini` eliminates ambiguity by anchoring builds to immutable TeX Live snapshots (`snapshot_id`, `tlpdb_sha256`, platform runtime SHA-256s) and per-project revision lockfiles (`texmini.lock`), surviving rolling CTAN drift, annual TeX Live rollovers, and expired upstream GPG keys.

### 3. Hermetic by default, explicit about host dependencies
Keep `pdfLaTeX` as the fully self-contained default tier (zero host OS font or external binary dependencies). Treat `lualatex`, `xelatex`, and `--shell-escape` as explicit opt-ins. Under `--reproducible`, enforce deterministic PDF output (`SOURCE_DATE_EPOCH`, `FORCE_SOURCE_DATE=1`, `TZ=UTC`) and detect or reject host-environment leaks (OS system fonts, `--shell-escape`). Offer digest-pinned Linux containers (`--platform linux/amd64`) as the clean escalation path for cross-OS and cross-CPU byte-identity.

### 4. Airtight isolation, never silent mutation
Scope managed runtimes and caches per `snapshot_id` (`~/.texmini/runtimes/<snapshot_id>/`) and move toward immutable, per-lockfile `TEXMF` views so a `--locked` build on a messy developer machine sees the exact same TeX tree as a clean CI runner. Never touch system TeX installations or silently mutate existing user state.

### 5. Provision the toolchain—never repair the document
Automatic recovery may mutate only the managed runtime when authoritative TeX Live metadata unambiguously identifies a missing dependency. `texMini` never edits project files, swaps engines, enables `--shell-escape`, or speculates on LaTeX authoring errors. See [Diagnostic Responsibility](diagnostic-responsibility.md).

### 6. Build with the Bitter Lesson: invest in ground truth and verifiers, not fragile heuristics
As AI agents grow stronger, hand-crafted log parsers and brittle recovery heuristics lose value while **immutable ground truth** (frozen snapshots, lockfiles, recorded provenance) and **deterministic verifiers** (exit codes, incomplete-PDF detection, drift checks, byte-identical output checks) become *more* valuable. Freeze complexity on log-scraping heuristics; invest engineering effort in airtight isolation, bundling, and verification contracts.

### 7. Minimal, portable, and public-good infrastructure
Keep the orchestrator lightweight (universal Python wheel, minimal dependencies, SHA-256-verified HTTPS downloads) and the package mirror portable and cheap to sustain—served from immutable zero-egress storage (e.g., Cloudflare R2, overridable via `TEXMINI_REPOSITORY`) and exportable into small offline archival bundles (`texmini bundle`) so published papers remain buildable decades later even if any individual host disappears.

---

## Explicit Non-Goals (Where Not to Spend Effort)

- **Aggressive micro-optimization or binary shrinking:** Do not add complexity to shave milliseconds off `latexmk` or tens of megabytes off TinyTeX at the expense of clarity or hermeticity.
- **Expanding TeX error-scraping catalogs:** Existing recovery coverage is sufficient; do not build package-specific diagnostic recipes or guess fixes for LaTeX errors.
- **Building a walled-garden Overleaf clone or monolithic science platform:** Stay a thin, composable CLI primitive that plugs seamlessly into `git`, `uv`, CI, containers, and any coding/research agent.
- **Stuffing source code inside PDFs:** The readable Git repo / archival bundle + tracked ledger is the canonical scientific artifact; the PDF is its deterministic compiled view (avoiding publisher stripping, AV/security flags, and data-size limits).
- **Mandatory Docker on day one:** Keep native `uv` + `texMini` frictionless for daily writing and agent workflows; use containers as an opt-in verification and archival layer, not a prerequisite.
