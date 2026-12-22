# Archival Bundles

`texmini.lock` and the immutable snapshot mirror cover day-to-day work. A finished paper that goes into a long-term deposit (Zenodo, OSF, a replication package) should also build when every mirror is gone. `texmini bundle` exports the paper's locked TeX closure as one deterministic offline archive. `texmini --locked --bundle` builds from that archive alone.

The bundle holds only the TeX closure. The readable project (sources, data, analysis code, `texmini.lock`) stays the canonical artifact, and the PDF is its compiled view.

## Creating a bundle

```bash
texmini bundle paper.tex                                    # small closure for this platform
texmini bundle --include-runtime paper.tex                  # + pinned TinyTeX archive: fully air-gapped
texmini bundle --include-runtime --platform linux-x86_64 paper.tex -o paper-linux.tar
texmini bundle --platform darwin --platform linux-x86_64 --json paper.tex   # --all-platforms needs Windows (see below)
```

- `-o PATH` writes a `.tar` archive, or a directory for any other path. The default is `<document>-texmini-bundle.tar` beside the document. An existing path is replaced only if it is already a texMini bundle of the same form (or an empty directory); anything else is refused with a request to remove it or choose another path. There is no `--force`.
- `--platform KEY` (repeatable) or `--all-platforms` selects the platforms: `darwin`, `linux-x86_64`, `linux-arm64`, `linuxmusl-x86_64`, `windows-x86_64`. The default is the current platform.
- `--include-runtime` adds the pinned TinyTeX archive for every selected platform.
- `--json` prints the output path, its SHA-256, and the bundle index.

A project needs a `texmini.lock` that pins `tlpdb_sha256`. No prior build is required. texMini fetches each container from the lock's repository, or reuses its verified download cache (`archives/` and `assets/` in the state directory, managed by `texmini cache`). It checks every digest before writing the bundle, writes to a temporary path beside the output, runs the same verification an offline build runs (below) on that temporary copy, and only then moves it into place. A failed run leaves no partial output.

## Layout

The layout mirrors the snapshot bucket, so an extracted bundle is also a partial `tlnet` mirror:

```text
bundle.json                          index: snapshot, digests, per-platform package sets
texmini.lock                         canonical copy of the project's lockfile
tlnet/tlpkg/texlive.tlpdb.xz         the snapshot database pinned by tlpdb_sha256
tlnet/archive/<pkg>.tar.xz           locked packages not provided by the TinyTeX baseline
tlnet/archive/<pkg>.<arch>.tar.xz    their binaries for each selected platform
tinytex/TinyTeX-1-...                pinned TinyTeX archive per platform (--include-runtime)
```

The archive is an uncompressed ustar file. Its contents are already xz-compressed. Members are sorted, each parent directory has an explicit entry, and every member has the same timestamp (1980-01-01), owner 0, and mode 0644 or 0755. `bundle.json` contains no timestamps. Bundling the same lockfile twice yields byte-identical archives. Paths longer than 100 bytes use ustar's standard prefix field; a single path component over 100 bytes cannot be stored and fails clearly (the longest container path in `tl-2026.08` is 64 bytes).

### Platforms

Locked packages that ship with TinyTeX are taken from the runtime, not the bundle. texMini computes the non-baseline package set separately for each selected platform. It uses the package database of that platform's own SHA-256-verified TinyTeX archive. This is the recorded baseline for the installed platform; for other platforms, texMini stream-reads the single database member from the archive. The bundle holds the union of these sets, and `bundle.json` records each platform's set. Binary companions are included for every architecture that platform's baseline database records, which is exactly the set a locked build on that platform requires. TinyTeX's Windows archive is a 7-Zip self-extracting executable, so `--platform windows-x86_64` works only on Windows. Elsewhere it fails with a clear error rather than guessing. A follow-up could ship a pinned per-platform baseline index with texMini, generated when a snapshot is frozen, so that any host can bundle for every platform.

## Sizes

Real numbers for snapshot `tl-2026.08`:

| Content | Size |
| --- | --- |
| Snapshot database (`texlive.tlpdb.xz`, always included) | 2.1 MB |
| Typical macro packages (`lipsum`, `biblatex`, `pgf`, `newtx`) | 0.1, 0.4, 0.8, 6.2 MB |
| TinyTeX archive per platform | darwin 67.1, linux-x86_64 54.0, linux-arm64 53.2, linuxmusl-x86_64 55.2, windows 73.7 MB |
| All five TinyTeX archives | 303 MB |

Most papers produce a closure of a few megabytes, small enough to commit beside the lockfile. Papers that use `biber` are the exception. Its binaries are 70.9 MB for darwin, 25.1 MB for x86_64-linux, 32.3 MB for aarch64-linux, 20.4 MB for x86_64-linuxmusl, and 24.4 MB for windows, or 173 MB for all platforms.

## Building from a bundle

```bash
texmini --locked --reproducible --bundle paper-texmini-bundle.tar paper.tex
texmini --locked --offline paper.tex      # no bundle: an installed runtime and store only
```

`--bundle` accepts the archive or an extracted bundle directory. Both `--bundle` and `--offline` require `--locked`. The unlocked recovery path installs packages with tlmgr, and its downloads cannot be guaranteed to stay offline. `--bundle` may populate the package store even with `--no-install`, because the user named the bundle explicitly.

### Trust chain

The bundle is never trusted. The trust anchors are the project's own `texmini.lock` and the runtime manifest packaged with texMini. Every member is verified before anything is extracted, installed, or compiled:

1. Each member must be a regular file with a safe relative name. Links, duplicates, path traversal, and special files are rejected by the same member validation the package store uses. An archive is read through one file descriptor opened at the start, so replacing the file mid-build has no effect. Directory members are opened without following links and must still be regular files when read; unreadable members are integrity failures.
2. `bundle.json` must name the lock's `snapshot_id` and `tlpdb_sha256`. It must list exactly the members present, each once, with an integer size and hex SHA-256 that match.
3. The package database must match the lock's `tlpdb_sha256`. It is read once; the hashed bytes are the bytes decompressed, with a 256 MB output cap (the real database is 17.9 MB).
4. Each container must be a locked package or one of its `<package>.<arch>` binaries present in that database, and its SHA-512 must match `containerchecksum` there.
5. Each TinyTeX archive must match the SHA-256 that texMini's runtime manifest pins.

Members are verified a second time while they are copied into the store or the runtime. Any mismatch produces the `integrity` failure kind with exit status 1, names the member, and leaves nothing extracted. If the lockfile differs from the bundle's copy in anything other than the snapshot and database, the result depends on content. A locked package the bundle lacks fails with a clear "not in the bundle" error.

### Offline enforcement

Every texMini download goes through one function, `texmini._download.download`. A test enforces that no other module opens network connections. With `--offline` or `--bundle`, texMini sets `TEXMINI_OFFLINE=1` for the build. That function then refuses every URL, including from the tlmgr download helper in subprocesses. If no runtime is installed and the bundle does not contain one for this platform, the build stops before creating any state. Commands that a document runs under `--shell-escape` are outside this guarantee.

## A deposit recipe

texMini itself is a small universal wheel. Archive the wheel beside the bundle so that the deposit does not depend on PyPI:

```bash
texmini bundle --include-runtime --platform linux-x86_64 paper.tex -o deposit/paper-texmini-bundle.tar
pip download --no-deps "texmini==$(python -c 'import json;print(json.load(open("texmini.lock"))["texmini_version"])')" -d deposit/
# later, offline:
pip install --no-index deposit/texmini-*.whl
texmini --locked --reproducible --bundle deposit/paper-texmini-bundle.tar paper.tex
```

On macOS and Linux, TinyTeX also needs Perl on the host. Use `--platform linux-x86_64` together with the pinned Docker image for cross-OS byte identity.
