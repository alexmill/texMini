# Receipts, verification, and CI

A paper's canonical artifact is its readable repository: data, analysis code, tracked results, `.tex` sources, and the environment closures `uv.lock` and `texmini.lock`. The PDF is a deterministic view of that repository. A **build receipt** records that view, and `texmini verify` checks it again on any machine.

## Quick start: GitHub Actions workflow

For a repository with a committed `texmini.lock`, `paper.receipt.json`, and `paper.pdf`, run **`texmini verify` directly**—never run an in-place build first. An in-place build uses the latest commit's `SOURCE_DATE_EPOCH` and would overwrite `paper.pdf` before `verify` checks `pdf_on_disk` against the receipt's recorded timestamp.

Drop this into `.github/workflows/verify-pdf.yml` (pin the release that wrote the receipt, and match the receipt's runner platform or record the receipt with `--container` and keep `ubuntu-24.04`):

```yaml
name: Verify PDF
on: [pull_request, push]
jobs:
  verify:
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v6
      - run: uvx texmini==0.8.2 verify --json paper.tex
```

Every nonzero exit from `texmini verify`—including `3` (`platform_mismatch` / inconclusive)—fails the job automatically.

If a repository has `texmini.lock` but **no committed receipt** (compile-only CI), run:

```yaml
      - run: uvx texmini==0.8.2 --json --locked --reproducible paper.tex
```

For a full data-to-PDF workflow that regenerates upstream analysis outputs before PDF verification, see [`examples/reproducible-paper/verify-paper.yml`](../examples/reproducible-paper/verify-paper.yml) and [CI](#ci) below.

## Writing a receipt

```bash
texmini --locked --reproducible --receipt paper.tex          # paper.receipt.json beside paper.tex
texmini --locked --reproducible --receipt=out/r.json paper.tex
texmini --container --locked --reproducible --receipt paper.tex   # built and recorded in the pinned image
```

`--receipt` requires `--locked --reproducible`, because only those builds can be reproduced. The default name is `<jobname>.receipt.json` beside the document. texMini writes the receipt only when the build succeeds with no host leaks and no missing characters, citations, or references.

A receipt records, and `verify` replays, exactly one kind of latexmk pass-through argument: `-jobname=NAME` with a plain file name (pdfTeX derives the PDF `/ID` and the output name from it). Any other argument (`-e`, `-r`, `-outdir`, `-auxdir`, `-latexoption=…`, `-pdflatex=…`, `-usepretex`, engine selectors, unknown options) stops `--receipt` with "--receipt cannot record…", and a receipt that contains one is rejected as invalid (exit 2). Settings that change the PDF belong in the project `latexmkrc`, which the receipt hashes as an input.

For LuaLaTeX, LuaTeX derives the PDF trailer `/ID` from the absolute output path, so the same project built in two directories differs only in `/ID`. Under `--reproducible`, texMini's own latexmkrc fixes `/ID` with LuaTeX's `\pdfvariable trailerid`, computed from `SOURCE_DATE_EPOCH` and the document name. It prepends that one primitive before `\input{paper.tex}` and does not edit the document. A project latexmkrc that replaces `$lualatex` drops it, and the PDF then depends on the checkout path. pdfTeX and XeTeX `/ID`s do not depend on the path.

```json
{
  "container": null,
  "document": "paper.tex",
  "engine": "pdflatex",
  "host_leaks": [],
  "inputs": {
    "generated/fig-dose-response.pdf": "63e282d1…",
    "generated/results.tex": "862d4efd…",
    "generated/table-regression.tex": "4245a360…",
    "paper.tex": "f361fd20…"
  },
  "jobname": "paper",
  "latexmk_args": [],
  "latexmkrc": null,
  "lock_sha256": "…",
  "packages": {"graphics": 79234, "latex": 79618, "…": 0},
  "pdf": "paper.pdf",
  "pdf_sha256": "baf335a8…",
  "platform": "darwin",
  "schema_version": 1,
  "shell_escape": false,
  "snapshot_id": "tl-2026.08",
  "source_date_epoch": "1767225600",
  "texmini_version": "0.8.1",
  "tlpdb_sha256": "fb1e2d54…",
  "view_key": "…"
}
```

The JSON has sorted keys, two-space indentation, and a trailing newline. Paths are POSIX, NFC-normalized, and relative to the document's directory. The receipt contains no timestamps, user names, host names, or absolute paths, so identical builds write byte-identical receipts in any directory.

### Which files count as inputs

texMini classifies files from the structure of the TeX recorder file (`.fls`) and latexmk's database (`.fdb_latexmk`). It does not read the log.

- **Inputs:** every file the build read. This includes files that only BibTeX, Biber, or makeindex read, such as `.bib` and local `.bst` files, which appear only in `.fdb_latexmk`. A project `latexmkrc` or `.latexmkrc` that the build used is also an input.
- **Generated files, not recorded:** `.fls` OUTPUT entries, latexmk's generated files, and any input that another rule produced, such as `.aux`, `.toc`, `.out`, and `.bbl` when BibTeX ran. These are functions of the inputs and the TeX tree, and the PDF hash already covers them. A committed `.bbl` that no rule produces is an input.
- **The TeX runtime, not recorded:** the isolated view, the package store, and the TinyTeX baseline. The lockfile digest and `view_key` pin them instead.
- **The project boundary:** the nearest ancestor directory with `.git`, else the document's directory. A file read from outside the boundary stops the receipt with an error that names it. So does a symlink inside the project whose target is outside it.
- **Case-only name matches:** `\input{Results}` finding `results.tex` works only on case-insensitive filesystems, so it is an error. A symlinked input is recorded under the path TeX used and hashed by content.

## `texmini verify`

```bash
texmini verify paper.tex
texmini verify --json paper.tex          # JSON on stdout, progress on stderr
texmini verify --offline paper.tex       # or --bundle PATH, as for --locked builds
texmini verify --receipt=out/r.json --keep paper.tex
```

The checks run in order, and verification stops at the first stage that fails:

| Check | Fails when |
| --- | --- |
| `receipt` | The receipt is missing or invalid, or names a path that leaves the project, lexically (`..`) or through a symlink (exit 2; nothing outside is read or hashed). After the rebuild: a recorded field the rebuild reproduces differs (exit 1). |
| `lock` | `texmini.lock` differs from `lock_sha256`; changed fields such as `packages.natbib` are named. |
| `inputs` | A recorded input is changed or missing; each file is named with both hashes. |
| `pdf_on_disk` | The PDF beside the document is not the receipt's PDF. This check is skipped if no PDF is present. |
| `rebuild`, `host_leaks`, `complete_pdf` | The fresh build fails, loads host files, or has missing content. |
| `pdf_sha256` | The rebuilt PDF is not byte-identical to the receipt's. |

For the rebuild, texMini copies exactly the recorded inputs, the lockfile, and the project `latexmkrc` into a temporary directory with the same relative layout. pdfTeX derives the PDF `/ID` from the output file name, so the layout must match. texMini then runs a `--locked --reproducible` build there with the receipt's `SOURCE_DATE_EPOCH`. A later git commit therefore cannot change the date in the PDF. If the build reads a file the receipt does not list, verification fails. After the rebuild, every recorded field that the rebuild also produces must equal the rebuilt receipt's: `document`, `jobname`, `latexmk_args`, `latexmkrc`, `engine`, `shell_escape`, `snapshot_id`, `tlpdb_sha256`, `lock_sha256`, `packages`, `source_date_epoch`, `container`, `pdf`, and, when the rebuild runs on the receipt's platform or in its container, `platform` and `view_key`. A cross-platform rebuild cannot observe the receipt's platform; if the PDF still matches, verify passes and says the platform claim was not checked. `texmini_version` is informational. A receipt with a `container` is rebuilt in that image. verify never writes inside the project, and it removes the temporary directory on every exit, including Ctrl-C, unless you pass `--keep`.

| Exit | Status | Meaning |
| --- | --- | --- |
| 0 | `verified` | Inputs match and the PDF was reproduced byte for byte. |
| 1 | `mismatch`, `rebuild_failed` | An input, the lock, the PDF on disk, or the rebuild differs, or the rebuild failed. |
| 2 | `error` | Usage error, the receipt is missing or invalid, or verify itself failed (for example the engine could not start). |
| 3 | `platform_mismatch` | Inconclusive: the PDF differs, but the receipt came from another platform or from a container that cannot run here. |

**CI must treat every nonzero exit as failure, including 3.** Inconclusive means the PDF was not verified. With `--json`, every exit path, errors included, prints exactly one JSON object on stdout.

The `--json` report contains `status`, `exit_code`, `message`, `checks` (each with `name`, `status`, and `detail`), `mismatches` (each with `kind`, `path`, `field`, `expected`, and `actual`), and `platform` (the receipt's platform, the current platform, and the container).

### Platforms

`pdf_sha256` is tied to the platform that produced it, and the receipt records that platform. In testing, a locked reproducible pdfLaTeX build was byte-identical on macOS arm64, Linux arm64, and Linux x86-64. That held for the TeX Live snapshot tested here; texMini does not guarantee it in general. If the PDF differs and the receipt came from another platform, `verify` exits 3 with an explanation instead of a bare hash mismatch. Run verification on the receipt's platform, or record the receipt with `--container`. verify then rebuilds in the same digest-pinned image on any OS that has Docker or Podman.

### Untrusted repositories

A receipt is untrusted input; `verify` validates it before reading anything. A project's `latexmkrc`, however, is Perl code that latexmk executes. It is part of the project, and the receipt hashes it, but texMini does not sandbox it. **Building or verifying an untrusted repository natively runs its `latexmkrc` on your machine.** For third-party repositories, use a `--container` receipt (or build with `--container`), which runs in the pinned image with only the project mounted, and pass `--bundle PATH` (or `--offline`): texMini then runs the container with `--network none`.

Shell escape follows the lock. Without `shell_escape: true` in `texmini.lock`, `--locked` builds:

- reject latexmk arguments that replace or extend the engine command: `-latexoption=…`, `-pdflatex=…` (and the other engine commands), `-e`, `-r`, `-pretex=…`, and `-usepretex`;
- pass `-shell-restricted` last among the engine options (`%O`), so a latexmkrc whose engine command uses `%O` cannot re-enable `\write18`;
- check the engine's own header line in the log (`restricted \write18 enabled.` or, for LuaTeX, `restricted system commands enabled.`), and reject the build, with no lock or receipt written, if the engine ran with unrestricted shell escape. A latexmkrc that drops `%O` can still run commands *during* that build; the check makes it fail instead of producing a receipt. It is not a sandbox.

### Container claims

A receipt's `container` and the lock's `container_image` are stamped only when texMini runs on Linux, `TEXMINI_IN_CONTAINER=1` is set, and the root-owned marker `/etc/texmini/container-image` that texMini's Dockerfile bakes into the image exists. A receipt that pairs a `container` with a non-Linux platform is invalid. This guards against an accidental claim, such as an exported variable on a laptop; it is tamper-evidence, not proof. The proof is `texmini verify` rebuilding in the recorded image.

## Integrating with an analysis pipeline (example)

[`examples/reproducible-paper`](../examples/reproducible-paper) is an optional integration example showing how texMini's narrow waist (LaTeX lockfile, receipt, and PDF verification) composes with an external Python analysis script and hashed result ledger:

| File | Role |
| --- | --- |
| `data/trials.csv` | Raw data (synthetic). |
| `pyproject.toml`, `uv.lock`, `.python-version` | The locked Python environment (only Matplotlib). |
| `analysis/run.py` | Fits the model with the standard library and writes every reported result and the ledger. |
| `generated/results.tex` | Scalars as macros (`\ResultSlope`, …). |
| `generated/table-regression.tex`, `generated/fig-dose-response.pdf` | The table and the figure. |
| `pubdata.toml` | Ledger of SHA-256s for the data, the script, `uv.lock`, and every output. |
| `analysis/check_ledger.py` | Checks the ledger against the files and against the receipt; fails if the receipt is missing or the paper reads a file under `generated/` that is not a ledger output. |
| `paper.tex` | Reports numbers only through `generated/`. |
| `texmini.lock`, `paper.receipt.json`, `paper.pdf` | The TeX closure, the receipt, and the verified view. |
| `verify-paper.yml` | The CI template below. |

```bash
cd examples/reproducible-paper
export SOURCE_DATE_EPOCH=1767225600 PYTHONHASHSEED=0 TZ=UTC MPLBACKEND=Agg
uv run --frozen python analysis/run.py                      # results, figure, ledger
texmini --locked --reproducible --receipt paper.tex         # PDF and receipt
uv run --frozen python analysis/check_ledger.py
texmini verify paper.tex
```

texMini knows nothing about the ledger. The ledger links the data and code to the results, and the receipt links the results to the PDF. Both use plain SHA-256 values for the same relative paths, so `check_ledger.py` can cross-check them in a few lines.

Matplotlib PDFs are deterministic once their creation date is removed. `run.py` passes `metadata={"CreationDate": None}`; setting `SOURCE_DATE_EPOCH` would also work. The statistics use exact standard-library arithmetic rather than BLAS, so the numbers do not depend on the machine. `SOURCE_DATE_EPOCH` is pinned to a publication date, so regenerating the receipt after an unrelated commit does not change the PDF.

## CI

[`verify-paper.yml`](../examples/reproducible-paper/verify-paper.yml) is a reusable GitHub Actions workflow. Copy it to `.github/workflows/` in the paper's repository. On every push it:

1. reruns the analysis from raw data;
2. fails if the tracked results or the ledger differ from the commit (`git diff --exit-code`, plus a check for untracked new outputs);
3. checks the ledger against the files and the receipt;
4. runs `texmini verify --json paper.tex`, which rebuilds the PDF and requires byte identity. Every nonzero exit fails the step, including 3 (inconclusive), because GitHub runs `run:` steps with `bash -e`.

The template pins its runner to the receipt's platform (`macos-15` for this example, whose receipt is `darwin`). For Linux runners, record the receipt with `--container`, keep `runs-on: ubuntu-24.04`, and leave the verify step unchanged; Docker is available on GitHub's Linux runners. For a paper in a subdirectory, set `defaults.run.working-directory`. The template pins `TEXMINI: texmini==0.7.1`; keep it at the release that wrote the receipt (its `texmini_version`), which must include `texmini verify`. To avoid downloading the runtime and locked packages on every run, cache `~/.texmini` keyed on `hashFiles('texmini.lock')`.
