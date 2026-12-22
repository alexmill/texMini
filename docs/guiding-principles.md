# Guiding Principles

This document defines the north star, core principles, and explicit non-goals that govern `texMini`'s architecture, priorities, and long-term direction.

## North Star

**Be the 10×–100× better LaTeX compiler for humans and AI agents.**

`texMini` occupies a strict, narrow waist: compiling and verifying real LaTeX projects without distribution management, Overleaf lock-in, or environment drift. Like `uv` for Python, it wins first on pure operational clarity and speed-to-working-PDF—and makes multi-year, byte-identical reproducibility (`texmini.lock`, frozen TeX Live snapshots, isolated views, offline bundles, and verifiable receipts) the effortless default rather than a chore.

---

## Core Principles

### 1. Real TeX Live without distribution management
Compile ordinary LaTeX projects (`pdfLaTeX`, `LuaLaTeX`, `XeLaTeX`, BibTeX/Biber, `latexmkrc`, indices, glossaries) with no new markup language or project rewrite. Provision only what a document needs into private, easily removable state so researchers and agents working in local Git repos get zero-friction LaTeX out of the box.

### 2. Zero-ambiguity reproducibility over ad-hoc repair
Even a super-intelligent agent debugging a broken LaTeX setup introduces silent patches—making it impossible to separate environment drift from a document change. `texMini` eliminates ambiguity by anchoring builds to immutable TeX Live snapshots (`snapshot_id`, `tlpdb_sha256`, platform asset SHA-256s), per-project revision lockfiles (`texmini.lock`), and verifiable build receipts (`texmini verify`), surviving rolling CTAN drift, annual TeX Live rollovers, and expired upstream GPG keys.

### 3. Hermetic by default, explicit about host dependencies
Keep `pdfLaTeX` as the fully self-contained default tier (zero host OS font or external binary dependencies). Treat `lualatex`, `xelatex`, and `--shell-escape` as explicit opt-ins. Under `--reproducible`, enforce deterministic PDF output (`SOURCE_DATE_EPOCH`, `FORCE_SOURCE_DATE=1`, `TZ=UTC`) and detect or reject host-environment leaks (OS system fonts, `--shell-escape`). Provide digest-pinned Linux containers (`--container`, `--platform linux/amd64`) as the clean escalation path for cross-OS and cross-CPU byte-identity.

### 4. Airtight isolation and single-source consistency
Never mutate system TeX installations or let packages installed for one paper silently satisfy another paper's `--locked` build. Compose isolated trees from an immutable package store, maintain multi-snapshot compatibility so one current `texMini` can build historical `texmini.lock` files, and converge on self-built per-platform TeX Live baselines assembled directly from each frozen `tlnet` snapshot—eliminating version skew and external packaging middlemen.

### 5. Provision the toolchain—never repair the document
Automatic recovery may mutate only managed TeX state when authoritative TeX Live metadata unambiguously identifies a missing dependency. `texMini` never edits project files, swaps engines, enables `--shell-escape`, or speculates on LaTeX authoring errors. See [Diagnostic Responsibility](diagnostic-responsibility.md).

### 6. Build with the Bitter Lesson: ground truth, verifiers, and real-world oracles
As AI agents grow stronger, hand-crafted log-scraping heuristics lose value while **immutable ground truth** (frozen snapshots, lockfiles, receipts), **crisp machine-readable verification** (exit codes, `--json` output, incomplete-PDF detection, host-leak checks), and **real-world paper test corpora** become more valuable. Freeze complexity on log-parsing heuristics; invest in real-world reliability, clean agent ergonomics, and unbreakable verification contracts.

### 7. Boring specs and replaceable infrastructure
Keep `texmini.lock`, `receipt.json`, and snapshot manifests minimal, self-describing plain JSON that any tool could reimplement decades later. Align canonical annual snapshots with permanent institutional archives (such as TUG's `tlnet-final`) so any hosted mirror (e.g., Cloudflare R2) acts as a fast, replaceable CDN cache—never a single point of failure—and preserve offline archival bundling (`texmini bundle`) for air-gapped permanence.

---

## Explicit Non-Goals (Where Not to Spend Effort)

- **Scope creep beyond LaTeX compilation:** `texMini` is a composable Unix/CLI LaTeX primitive—not a data-analysis orchestrator, Python/R workflow engine, scientific ledger platform, or Overleaf clone.
- **Chasing marginal size reductions or file-level TeX slicing:** Do not slice individual files out of LPPL TeX packages just to shave megabytes off bundles or runtimes; whole verified packages preserve license hygiene and let reviewers edit and recompile documents.
- **Replacing `latexmk` with a second divergent replay driver:** Verification must execute the same real build driver so custom `latexmkrc` rules and multi-pass convergence match production builds.
- **Expanding TeX error-scraping catalogs:** Existing recovery coverage is sufficient; do not accumulate package-specific repair recipes or speculative advice for LaTeX errors.
- **Stuffing source code inside PDFs:** The readable Git repo / archival bundle is the canonical source; the PDF is its deterministic compiled output (avoiding publisher stripping, security-scanner flags, and size limits).
- **Mandatory containers on day one:** Keep native `uvx texmini` frictionless for daily writing and agent loops; treat containers as an opt-in verification and cross-OS archival layer.
