# Deployment Status

Verified on 2026-12-22 (America/Los_Angeles).

texMini 0.7.1 is available from [PyPI](https://pypi.org/project/texmini/0.7.1/), [GitHub Releases](https://github.com/alexmill/texMini/releases/tag/v0.7.1), and GHCR as `ghcr.io/alexmill/texmini:0.7.1`.

## Release

The annotated [v0.7.1 tag](https://github.com/alexmill/texMini/tree/v0.7.1) points to [commit 9ac8d3f](https://github.com/alexmill/texMini/commit/9ac8d3f3155067332d8f808162a52a82934f245a). All 14 [CI jobs](https://github.com/alexmill/texMini/actions/runs/51149201911) and all nine [release jobs](https://github.com/alexmill/texMini/actions/runs/51149209015) passed. The local offline suite passed all 439 tests, with the four opt-in live suites skipped.

This release adds isolated per-lockfile TeX views for `--locked` builds, [archival bundles and offline builds](docs/archival-bundles.md), [`--container`](docs/containers.md) with digest-pinned images, and [build receipts with `texmini verify`](docs/ci-verification.md). It uses the same frozen snapshot as 0.7.0: the [manifest](src/texmini/runtime_manifest.json) pins TinyTeX 2026.08 and the SHA-256 of the compressed TeX Live 2026 database under `snapshots/tl-2026.08/` on the [frozen mirror](docs/r2-mirror.md).

## Package integrity

The public PyPI downloads and GitHub release assets have the same SHA-256 digests.

| Artifact | SHA-256 |
| --- | --- |
| `texmini-0.7.1-py3-none-any.whl` | `1f250ca202660b1fd34141f2739215e6ab380eed80642f592918afbb4d98a52d` |
| `texmini-0.7.1.tar.gz` | `58d794f28cdf27a3b4fdee1014e328456fec8e395e77a0b34f49f55f530a0694` |

The GitHub Release also attaches `texmini-image.txt`, new in this release. It holds the digest-pinned image reference:

```
ghcr.io/alexmill/texmini@sha256:92583c5d3fa1f1b307ba559636a1d28b79f1830580aedd82b12c88fa12379e10
```

That digest is the index `ghcr.io/alexmill/texmini:0.7.1` resolves to, and the index contains Linux AMD64 and ARM64 manifests. `gh attestation verify` accepted GitHub's provenance attestation for the digest against this repository. The image carries the `/etc/texmini/container-image` marker that container receipts require.

## Reproducibility check

These checks used the published artifacts and the committed [`examples/reproducible-paper`](examples/reproducible-paper) project, with `SOURCE_DATE_EPOCH=1767225600`.

- A fresh `uvx --from texmini==0.7.1 texmini verify --json paper.tex` from PyPI, in a new runtime on macOS Apple Silicon, downloaded the runtime and package database from `tmnet.alexmiller.phd` and exited 0 with status `verified`. All eight checks passed.
- A `--locked --reproducible` build of the same project in the published Linux AMD64 image produced the same PDF as the committed receipt.

The PDF's SHA-256 in both cases was `baf335a832e90501f3e1af6c74c312a86bcf670a7690a0d63c4fc71da94d1164`.

Run the following from the directory containing the document and lockfile.

```sh
docker run --rm --platform linux/amd64 \
  -v "$PWD:/work" -e SOURCE_DATE_EPOCH=1767225600 \
  ghcr.io/alexmill/texmini@sha256:92583c5d3fa1f1b307ba559636a1d28b79f1830580aedd82b12c88fa12379e10 \
  --locked --reproducible paper.tex
```

## Not covered by these checks

- Locked views, bundles, and receipts have not been run on a real Windows host. The Windows unit suite and native smoke build pass in CI.
- Podman, rootless Docker, and SELinux hosts are covered by unit tests only.
- `texmini bundle --all-platforms` needs a Windows host.
