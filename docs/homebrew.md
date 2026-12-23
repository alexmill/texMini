# Homebrew Distribution

texMini supports installation through a Homebrew tap (`alexmill/homebrew-tap`) for macOS and Linux users who do not live in Python/`uv`.

## Installing from the tap

```bash
brew install alexmill/tap/texmini
texmini paper.tex
```

The checked-in formula [`packaging/homebrew/texmini.rb`](../packaging/homebrew/texmini.rb) tracks the latest published PyPI sdist (`0.8.2`) and installs texMini plus its single pinned runtime dependency (`pygments==2.20.0`) into an isolated Homebrew-managed Python virtualenv with verified PyPI source SHA-256 digests.

## Setting up and updating the tap (2 steps)

1. **Create the tap repository** `alexmill/homebrew-tap` on GitHub containing `Formula/texmini.rb`.
2. **Generate and push the formula** from a built sdist:

```bash
uv build --sdist
uv run python scripts/render_homebrew_formula.py \
  --sdist dist/texmini-0.8.1.tar.gz \
  -o packaging/homebrew/texmini.rb
```

Copy `packaging/homebrew/texmini.rb` to `Formula/texmini.rb` in `alexmill/homebrew-tap`, or automate updates during GitHub Releases by setting two repository settings in `alexmill/texMini`:

- Repository variable `HOMEBREW_TAP_REPO` (for example `alexmill/homebrew-tap`)
- Repository secret `HOMEBREW_TAP_DEPLOY_KEY` (recommended: an Ed25519 SSH deploy key with write access scoped exclusively to the tap repository — never expires silently) or `HOMEBREW_TAP_TOKEN` (fine-grained PAT with `contents: write` on the tap repository)

When `HOMEBREW_TAP_REPO` is unset, `.github/workflows/release.yml` skips the tap update step cleanly without affecting PyPI, GHCR, or GitHub Release publishing.
