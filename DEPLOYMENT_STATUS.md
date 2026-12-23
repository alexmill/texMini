# Deployment Status

Verified on 2026-12-22 (America/Los_Angeles).

texMini 0.8.0 is available from [PyPI](https://pypi.org/project/texmini/0.8.0/), [GitHub Releases](https://github.com/alexmill/texMini/releases/tag/v0.8.0), and GHCR as `ghcr.io/alexmill/texmini:0.8.0`.

## Release

The annotated [v0.8.0 tag](https://github.com/alexmill/texMini/tree/v0.8.0) points to [commit a41adb8](https://github.com/alexmill/texMini/commit/a41adb8a526344abd107865badc2276738e9bb39). All 14 [CI jobs](https://github.com/alexmill/texMini/actions/runs/51210313809) and all nine [release jobs](https://github.com/alexmill/texMini/actions/runs/51211555849) passed. The local offline suite passed all 508 tests (with the opt-in live suites skipped), and the 19-project real-world stress-test corpus passed 19/19 across adaptive locking, isolated reproducible builds with receipts, `texmini verify`, offline bundle verification, and host-leak rejections.

This release adds structured `--json` compilation output, multi-snapshot lockfile compatibility (including `windows-x86_64` `.tar.xz` asset support and append-only `snapshots` preservation in `sync_tlnet_snapshot.py`), a 19-project real-world verification corpus with five bug fixes (non-UTF-8 TeX output decoding, `texmf-dist/doc` and `source` collision filtering, XeTeX `.xdv` native font tracking, `latexmkrc`-configured `jobname` receipts, and UTF-8 `.dfu` encoding map recovery), [`docs/specs.md`](docs/specs.md), [`skills/texmini/SKILL.md`](skills/texmini/SKILL.md), and Apple `container` support (introduced in `0.7.2`). It keeps the live `tl-2026.08` snapshot pin unchanged in [`src/texmini/runtime_manifest.json`](src/texmini/runtime_manifest.json).

## Package integrity

The public PyPI downloads and GitHub release assets have identical SHA-256 digests.

| Artifact | SHA-256 |
| --- | --- |
| `texmini-0.8.0-py3-none-any.whl` | `e25a7445db082c332715d2f6a85c877ec3286ff6904e51903317178b3fa1bf12` |
| `texmini-0.8.0.tar.gz` | `a704168dc723ef597ab3c62413b776c3b8b991eddcb0c57d81151fc738ab7e77` |
| `texmini-image.txt` | `c6038f15feb18d32312140ac6449e07cd6c00b3da5bae6fed02bfd370c831880` |

The GitHub Release attaches `texmini-image.txt` containing the attested multi-architecture (`linux/amd64`, `linux/arm64`) image reference:

```
ghcr.io/alexmill/texmini@sha256:c545a9744e1eccae1ce01305b2dbd35ffc4afc8a9fc08c485127de4183f0003d
```

```sh
texmini --lock --container \
  --container-image ghcr.io/alexmill/texmini@sha256:c545a9744e1eccae1ce01305b2dbd35ffc4afc8a9fc08c485127de4183f0003d \
  paper.tex
```
