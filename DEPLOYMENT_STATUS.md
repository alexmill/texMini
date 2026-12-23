# Deployment Status

Verified on 2026-12-22 (America/Los_Angeles).

texMini 0.8.2 is available from [PyPI](https://pypi.org/project/texmini/0.8.2/), [GitHub Releases](https://github.com/alexmill/texMini/releases/tag/v0.8.2), [Homebrew (`alexmill/homebrew-tap`)](https://github.com/alexmill/homebrew-tap), and GHCR as `ghcr.io/alexmill/texmini:0.8.2`.

## Release

The annotated [v0.8.2 tag](https://github.com/alexmill/texMini/tree/v0.8.2) points to [commit ad913bc](https://github.com/alexmill/texMini/commit/ad913bce18a39abcbf1f17c86e8538239398794e). All 14 [CI jobs](https://github.com/alexmill/texMini/actions/runs/51229930717) and all ten [release jobs](https://github.com/alexmill/texMini/actions/runs/51230824353) (including automated `publish-homebrew` via a scoped deploy key) passed. The local offline suite passed all 534 tests (with the opt-in live suites skipped), and the 19-project real-world verification corpus passed 19/19.

This release fixes the CI verification quick-start order (verifying committed PDFs directly before any in-place build), enforces single-object JSON output on every failure path of `texmini --json`, `texmini bundle --json`, and `texmini verify --json`, guarantees non-null `failure_kind` classifications (`invalid_arguments`, `missing_project_file`, `download_failed`, `runtime_error` added alongside all existing kinds), adds digest-verified mirror failover (`fallback_repositories` / `TEXMINI_FALLBACK_REPOSITORIES`), reports `pdf_sha256` equality separately from `view_key` metadata mismatches in `texmini verify`, publishes the compatibility & schema evolution policy in [`docs/specs.md`](docs/specs.md), and surfaces first-run footprint and `latexmkrc` trust boundaries in `README.md` and [`skills/texmini/SKILL.md`](skills/texmini/SKILL.md). It keeps the live `tl-2026.08` snapshot pin unchanged in [`src/texmini/runtime_manifest.json`](src/texmini/runtime_manifest.json).

## Package integrity

The public PyPI downloads, GitHub release assets, and automated Homebrew tap formula have identical SHA-256 digests.

| Artifact | SHA-256 |
| --- | --- |
| `texmini-0.8.2-py3-none-any.whl` | `4980c168daaf844bc26221e67ca2f6f703fab2e98f577993aeb977beadfc7d9e` |
| `texmini-0.8.2.tar.gz` | `797f369799b15e669d09026dcd5d01a8881906280142661e7f8a85d40386876e` |
| `texmini-image.txt` | `2fbd636aa461c929d7828fb510a1cf482ad01e98af81506bb2dea4d4bafff2ff` |

The GitHub Release attaches `texmini-image.txt` containing the attested multi-architecture (`linux/amd64`, `linux/arm64`) image reference:

```
ghcr.io/alexmill/texmini@sha256:e5a9aa596391f6bffe1246174120cc8400819638eadca194709ea6a21e12b3ed
```

```sh
texmini --lock --container \
  --container-image ghcr.io/alexmill/texmini@sha256:e5a9aa596391f6bffe1246174120cc8400819638eadca194709ea6a21e12b3ed \
  paper.tex
```
