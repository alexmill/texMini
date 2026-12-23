# texMini Artifact & Protocol Specifications

Boring, implementation-independent reference schemas for `texmini.lock`, build receipts, archival bundles, runtime manifests, and CLI JSON outputs. All formats are UTF-8 plain JSON (2-space indent, trailing newline) using lowercase hex digests (SHA-256 = 64 hex chars; SHA-512 = 128 hex chars) and POSIX relative paths unless stated otherwise.

---

## 1. Project Lockfile (`texmini.lock`, Schema v1)

Lives beside the root `.tex` file. Pins the exact TeX Live snapshot, engine, shell-escape policy, optional container image, and sorted TeX Live package revisions.

```json
{
  "schema_version": 1,
  "texmini_version": "0.8.1",
  "snapshot_id": "tl-2026.08",
  "repository": "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
  "tlpdb_sha256": "<64-hex or null>",
  "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
  "engine": "pdflatex",
  "shell_escape": false,
  "container_image": "ghcr.io/alexmill/texmini@sha256:<64-hex>",
  "container_platform": "linux/amd64",
  "packages": [
    { "name": "amsmath", "revision": 79234 }
  ]
}
```

**Verification rules:**
- `engine` ∈ `{"pdflatex", "lualatex", "xelatex"}`; `tlpdb_path` ∈ `{"tlpkg/texlive.tlpdb.xz", "tlpkg/texlive.tlpdb"}`; `repository` is an HTTPS URL without credentials.
- `container_image` and `container_platform` are omitted when unset; when set, `container_image` MUST carry `@sha256:<64-hex>` (no mutable tag) and `container_platform` ∈ `{"linux/amd64", "linux/arm64"}`.
- `packages` is sorted by `name` with no duplicates; architecture-only runtime packages (`*.windows`, etc.), `00texlive*`, `scheme-*`, and `collection-*` are excluded.
- **Locked build contract:** verify downloaded `tlpdb_path` against `tlpdb_sha256`; verify every unpacked `.tar.xz` container against its `containerchecksum` (SHA-512) in the verified TLPDB; compose an isolated TeX tree containing **only** the pristine baseline + locked packages; reject unlocked dependencies (`lock_drift`), inherited `TEXMF*`/`TEXINPUTS` variables, and (when `shell_escape` is `false`) unrestricted `\write18`.

---

## 2. Build Receipt (`<jobname>.receipt.json`, Schema v1)

Deterministic canonical JSON (`sort_keys=True`, `ensure_ascii=False`) binding project inputs, TeX closure, build settings, and output PDF digest. No timestamps, hostnames, usernames, or absolute paths.

```json
{
  "container": null,
  "document": "paper.tex",
  "engine": "pdflatex",
  "host_leaks": [],
  "inputs": { "paper.tex": "<64-hex>", "refs.bib": "<64-hex>" },
  "jobname": "paper",
  "latexmk_args": [],
  "latexmkrc": null,
  "lock_sha256": "<64-hex>",
  "packages": { "amsmath": 79234 },
  "pdf": "paper.pdf",
  "pdf_sha256": "<64-hex>",
  "platform": "darwin",
  "schema_version": 1,
  "shell_escape": false,
  "snapshot_id": "tl-2026.08",
  "source_date_epoch": "1767225600",
  "texmini_version": "0.8.1",
  "tlpdb_sha256": "<64-hex or null>",
  "view_key": "<64-hex or null>"
}
```

**Verification rules (`texmini verify`):**
1. **Static validation (before reading any project file):** `schema_version == 1`; `host_leaks == []`; `latexmk_args` contains at most one `-jobname=<plain-name>` token; `jobname` matches `-jobname`, the document stem (when `latexmkrc` is `null`), or a safe plain name configured by the hashed `latexmkrc`; `source_date_epoch` is 1–12 ASCII digits; `platform` ∈ `{"darwin", "linux-x86_64", "linux-arm64", "linuxmusl-x86_64", "windows-x86_64"}`; if `container` is non-null it has `{"image": "...@sha256:...", "platform": "linux/..."}` and `platform` starts with `"linux"`. Every path in `document`, `pdf`, `latexmkrc`, and `inputs` must stay within the project boundary (nearest `.git` ancestor, else document directory), lexically and after symlink resolution. Failure → exit `2`.
2. **Lock check:** `SHA256(texmini.lock) == lock_sha256`. Failure → exit `1`.
3. **Input check:** every `(path, sha256)` in `inputs` exists and matches on disk. Failure → exit `1`.
4. **PDF on disk:** if `pdf` exists on disk, `SHA256(pdf) == pdf_sha256` (skipped if absent). Failure → exit `1`.
5. **Isolated rebuild:** copy only `inputs`, `document`, and `texmini.lock` into a temporary directory preserving relative paths; run `--locked --reproducible` with `SOURCE_DATE_EPOCH=source_date_epoch`, `FORCE_SOURCE_DATE=1`, `TZ=UTC` (inside `container` if non-null). Require exit `0`, zero host leaks, zero incomplete-PDF warnings, identical metadata & input set, and `SHA256(rebuilt_pdf) == pdf_sha256`.
   - Exit codes: `0` (`verified`), `1` (`mismatch` / `rebuild_failed`), `2` (`error` / invalid receipt), `3` (`platform_mismatch`, inconclusive — treat nonzero as failure in CI).

---

## 3. Archival Bundle (`bundle.json`, Schema v1)

Uncompressed POSIX `ustar` tar archive (or extracted directory) with deterministic ordering: sorted paths, explicit parent directories, `mtime=315532800` (1980-01-01T00:00:00Z), `uid=0`, `gid=0`, `mode=0644` (files) / `0755` (dirs), no symlinks/hardlinks/duplicates.

```text
bundle.json
texmini.lock
tlnet/tlpkg/texlive.tlpdb.xz
tlnet/archive/<package>[.<arch>].tar.xz
tinytex/<pinned-baseline-archive>          # optional (--include-runtime)
```

**Trust & verification rules:**
- `bundle.json` is an index only, **never a trust root**. Trust comes solely from the project's `texmini.lock` (`snapshot_id`, `tlpdb_sha256`, `packages`) and the runtime manifest's pinned baseline asset SHA-256s.
- Before extracting or compiling: verify every member listed in `bundle.json` matches its actual size & SHA-256 with no extra or missing members; verify `SHA256(tlnet/<tlpdb_path>) == lock.tlpdb_sha256`; verify every `tlnet/archive/<pkg>.tar.xz` belongs to `lock.packages` (or an arch companion `<pkg>.<arch>`) and matches its SHA-512 `containerchecksum` in the verified TLPDB; verify every `tinytex/<asset>` matches the manifest's pinned SHA-256. Any mismatch fails with `integrity` before writing state.

---

## 4. Runtime Snapshot Manifest (`runtime_manifest.json`, Schema v1 / v2 / v3)

Pins the default TeX Live snapshot and (optionally) historical snapshots so one current `texMini` builds and verifies old `texmini.lock` files transparently.

- **v1:** `{schema_version: 1, tinytex_version, repository, assets}`.
- **v2 (current packaged format):** adds `snapshot_id`, `tlpdb_sha256`, `tlpdb_path`, `asset_base_url`, and optional append-only `snapshots: { "<historical_snapshot_id>": { ...same snapshot fields... } }`.
- **v3 (registry form):** `{schema_version: 3, default_snapshot: "<id>", snapshots: { "<id>": { ... } }}`.
- **Platform keys:** `darwin`, `linux-x86_64`, `linux-arm64`, `linuxmusl-x86_64`, `windows-x86_64`. Each asset has `{filename, sha256, format}`. `format` is `"tar.xz"` on POSIX and `"windows-sfx"` or `"tar.xz"` on `windows-x86_64`.
- Canonical annual freezes align with TUG's permanent `tlnet-final` archive (`https://ftp.math.utah.edu/pub/tex/historic/systems/texlive/<YEAR>/tlnet-final/`); any R2/S3 mirror acts as a replaceable CDN cache.

---

## 5. CLI JSON Output (`texmini --json`, Schema v1)

Emits exactly one JSON object on `stdout` on every exit path (all progress and `--verbose` transcripts go to `stderr`):

```json
{
  "elapsed_seconds": 0.42,
  "engine": "pdflatex",
  "failure_kind": null,
  "host_leaks": [],
  "lockfile": "texmini.lock",
  "log_path": "paper.log",
  "ok": true,
  "pdf_changed": true,
  "pdf_path": "paper.pdf",
  "pdf_sha256": "<64-hex or null>",
  "primary_error": null,
  "receipt": "paper.receipt.json",
  "returncode": 0,
  "schema_version": 1,
  "tex_file": "paper.tex",
  "warnings": []
}
```

- `ok` is `true` iff `returncode == 0`.
- `failure_kind` ∈ `{null, "ordinary", "incomplete_pdf", "lock_drift", "hermetic_violation", "disabled", "unmapped", "install_failed", "integrity", "ceiling", "unidentified", "container_unavailable", "container_platform"}`.
- `primary_error` is `null` on success or `{"file": str|null, "line": int|null, "message": str}` on failure.

`texmini verify --json` emits `{status, exit_code, document, receipt, message, checks, mismatches, platform, rebuilt_pdf, kept}` on stdout on every exit path (`0`/`1`/`2`/`3`), with progress routed to stderr.
