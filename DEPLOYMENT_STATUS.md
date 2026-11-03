# Deployment Status

Last verified: 2026-11-02 (America/Los_Angeles)

texMini `0.6.3` is publicly available from PyPI, GHCR, and GitHub Releases.

## Release

- Recovery implementation: [`d558272`](https://github.com/alexmill/texMini/commit/d558272a38cc14e861335e361aaf6866fa88c9a9)
- Release commit: [`cf9b2cb`](https://github.com/alexmill/texMini/commit/cf9b2cbe31e4d3d15935bd8e098885b595ac7983)
- Annotated tag: [`v0.6.3`](https://github.com/alexmill/texMini/tree/v0.6.3)
- Passing implementation CI: [run 41586139004](https://github.com/alexmill/texMini/actions/runs/41586139004)
- Passing release-commit CI: [run 41586830490](https://github.com/alexmill/texMini/actions/runs/41586830490)
- Passing release workflow: [run 41586832366](https://github.com/alexmill/texMini/actions/runs/41586832366)
- PyPI: <https://pypi.org/project/texmini/0.6.3/>
- GitHub Release: <https://github.com/alexmill/texMini/releases/tag/v0.6.3>
- GHCR: `ghcr.io/alexmill/texmini:0.6.3`

## Changes

- Centralize dependency authorization around requirement, absence, ownership, and provider evidence.
- Apply the same policy to source preflight, runtime recovery, languages, fonts, build tools, and the selected engine.
- Recover Babel language definitions and aliases through verified managed resources.
- Recover missing scalable font outlines on demand, including CM-Super, using recorded font usage and upstream mappings.
- Preserve package error locations and multiline explanations.
- Block speculative installations, project overrides, repeated attempts, and installation of an already available Biber.

## Package Integrity

Public PyPI file bytes and metadata hashes match the distributions from the release workflow:

| Artifact | SHA-256 |
| --- | --- |
| `texmini-0.6.3-py3-none-any.whl` | `2477788abbf99c48374e1472463118a5a6bb0102e64bdf0b26fa0a198824e8b2` |
| `texmini-0.6.3.tar.gz` | `e1d552ca2f14c398c6f01d07c09e5d7249a23a97410cea93256bcc86f07d27db` |

The wheel includes the recovery policy and font-resource index. Both distributions
exclude local benchmark results and demo output. The source archive retains the
reusable test sources and font-catalog maintenance script.

## Verification

All implementation CI, release-commit CI, and release jobs passed, including
Windows, both native macOS architectures, Linux glibc and musl, and both Docker
architectures. The suite contains 237 tests, including a 512-case authorization
matrix, with platform-specific skips where applicable. Thirteen real-document
stress cases on macOS met their expected outcomes and preserved source inputs.

Public installation was verified with
`uvx --index-url https://pypi.org/simple --from texmini==0.6.3 texmini --version`.
PyPI publication used GitHub Actions trusted publishing after approval of the
protected `pypi` environment under the user's explicit release authorization.
