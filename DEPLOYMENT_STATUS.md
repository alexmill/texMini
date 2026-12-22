# Deployment Status

Verified on 2026-12-22 (America/Los_Angeles).

texMini 0.7.0 is available from [PyPI](https://pypi.org/project/texmini/0.7.0/), [GitHub Releases](https://github.com/alexmill/texMini/releases/tag/v0.7.0), and GHCR as `ghcr.io/alexmill/texmini:0.7.0`.

## Release

The annotated [v0.7.0 tag](https://github.com/alexmill/texMini/tree/v0.7.0) points to [commit 88302d0](https://github.com/alexmill/texMini/commit/88302d009dfd85dfa8e819a4336b81f2167e4306). All 14 [CI jobs](https://github.com/alexmill/texMini/actions/runs/51015050414) and all nine [release jobs](https://github.com/alexmill/texMini/actions/runs/51016603705) passed. The local offline suite passed all 260 tests with a managed runtime available.

This release adds `texmini.lock`, snapshot-specific runtimes and reproducible builds. The [frozen mirror](docs/r2-mirror.md) holds 15,308 objects under `snapshots/tl-2026.08/`. The [manifest](src/texmini/runtime_manifest.json) pins TinyTeX 2026.08 and the SHA-256 of the compressed TeX Live 2026 database at revision 81663.

## Package integrity

The public PyPI downloads and GitHub release assets matched the workflow distributions byte for byte. Both distributions contain the tagged runtime manifest.

| Artifact | SHA-256 |
| --- | --- |
| `texmini-0.7.0-py3-none-any.whl` | `53a7926c9db58ddf1718bf0a7e5655bc4d673913e868fc2e41319a7dedab75e7` |
| `texmini-0.7.0.tar.gz` | `5fd187657e14e83792cbcf48c11c79240705b4faaeb3c1d990a918c29adef20f` |

The GHCR image index contains Linux AMD64 and ARM64 manifests. GitHub's provenance attestation verified the index digest against the release tag and commit.

## Reproducibility check

A fresh `uvx --from texmini==0.7.0 texmini --lock paper.tex` installation from PyPI downloaded the runtime, package database, and missing packages from `tmnet.alexmiller.phd`. The resulting lockfile matched the local wheel's lockfile. With the same epoch, native macOS on Apple Silicon and two fresh Linux AMD64 containers produced the same sample PDF. Its SHA-256 was `2df91fa94249e6bd4640575cf001a0fc4fa0f239186eec796ae2888b066c290c`.

Run the following from the directory containing the document and lockfile.

```sh
docker run --rm --platform linux/amd64 \
  -v "$PWD:/work" -e SOURCE_DATE_EPOCH=1767225600 \
  ghcr.io/alexmill/texmini@sha256:4a10cc335e88bc0dc768a261e35425576179742938f432c50e1a67ac28a4095c \
  --locked --reproducible paper.tex
```
