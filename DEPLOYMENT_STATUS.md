# Deployment Status

Verified on 2026-12-22 (America/Los_Angeles).

texMini 0.8.1 is available from [PyPI](https://pypi.org/project/texmini/0.8.1/), [GitHub Releases](https://github.com/alexmill/texMini/releases/tag/v0.8.1), [Homebrew (`alexmill/homebrew-tap`)](https://github.com/alexmill/homebrew-tap), and GHCR as `ghcr.io/alexmill/texmini:0.8.1`.

## Release

The annotated [v0.8.1 tag](https://github.com/alexmill/texMini/tree/v0.8.1) points to [commit d0ce23f](https://github.com/alexmill/texMini/commit/d0ce23f1a3407f14b357bc64adff205ef737957c). All 14 [CI jobs](https://github.com/alexmill/texMini/actions/runs/51219530811) and all nine [release jobs](https://github.com/alexmill/texMini/actions/runs/51220694819) passed. The local offline suite passed all 516 tests (with the opt-in live suites skipped), and the 19-project real-world verification corpus passed 19/19.

This release consolidates duplicated `.fls`/`.fdb_latexmk` recorder parsing and hashing into [`src/texmini/_recorder.py`](src/texmini/_recorder.py), resolves missing files in-memory from verified pinned `texlive.tlpdb` snapshots (eliminating `tlmgr search --global` on pinned snapshots), parallelizes verified package archive fetches in `view.py` and `bundle.py` (`TEXMINI_DOWNLOAD_CONCURRENCY`), adds Homebrew distribution support (`brew install alexmill/tap/texmini`), and tightens `README.md` and `docs/`. It keeps the live `tl-2026.08` snapshot pin unchanged in [`src/texmini/runtime_manifest.json`](src/texmini/runtime_manifest.json).

## Package integrity

The public PyPI downloads and GitHub release assets have identical SHA-256 digests.

| Artifact | SHA-256 |
| --- | --- |
| `texmini-0.8.1-py3-none-any.whl` | `feccfafade6f36323953529c9f86d7b32715ab974ca624c17c42b420e49ac36d` |
| `texmini-0.8.1.tar.gz` | `ef9b7f40682ad008bac88d0e054b8a602978ff1bf9c276e84fe8d7d7ed9f7bf8` |
| `texmini-image.txt` | `741f46182f53653390751058dc859f352447f582ecbbcc326b5c529cea6252c6` |

The GitHub Release attaches `texmini-image.txt` containing the attested multi-architecture (`linux/amd64`, `linux/arm64`) image reference:

```
ghcr.io/alexmill/texmini@sha256:1acfe5131a9ac57c19063a69802fb464862c230bf297218ae9fa2dc703f33d79
```

```sh
texmini --lock --container \
  --container-image ghcr.io/alexmill/texmini@sha256:1acfe5131a9ac57c19063a69802fb464862c230bf297218ae9fa2dc703f33d79 \
  paper.tex
```
