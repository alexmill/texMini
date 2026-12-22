# Container Builds (`--container`)

Native `uv` + texMini stays the everyday path. `--container` is the opt-in escalation for cross-OS and cross-CPU byte-identity: the same build runs inside a digest-pinned Linux image, so the TeX runtime, the libraries, and the CPU architecture are part of what the lock pins.

```bash
texmini --lock --container --container-image "$(cat texmini-image.txt)" paper.tex
texmini --locked --reproducible --container paper.tex
```

`texmini-image.txt` is attached to every GitHub Release from 0.7.1 on (see [Finding the image for a release](#finding-the-image-for-a-release)).

## Image pinning

- Images are named `[registry[:port]/]path[:tag]@sha256:<64 hex>`. `--lock --container` records the image in `texmini.lock` as `container_image` (digest only, any tag dropped) with `container_platform` (default `linux/amd64`). A native `texmini --lock` keeps an existing pin.
- `--locked --container` runs only the locked image. It fails before starting a container if the lock has no image, if `--container-image` is a tag, or if `--container-image`/`--container-platform` contradicts the lock (`lock_drift`).
- Unlocked `--container` accepts a tag such as `texmini:dev` with a warning, and `--lock` refuses to record one. texMini never turns a tag into a digest for you. Pass the digest-pinned reference explicitly.
- The image must provide the lock's TeX Live snapshot. Use the image released with the texMini version that wrote the lock.

## Finding the image for a release

A wheel cannot contain its own image's digest, so the release workflow publishes it next to the wheel. From 0.7.1 on, after the multi-architecture `ghcr.io/alexmill/texmini` image (linux/amd64 and linux/arm64) is pushed, the release workflow writes its index digest as one line, `ghcr.io/alexmill/texmini@sha256:<digest>`, to `texmini-image.txt`. It attaches that file to the GitHub Release alongside the distributions and repeats the reference at the top of the release notes. A release is not published without it. To pin the image for the texMini version you use:

```bash
gh release download v0.7.1 --repo alexmill/texMini --pattern texmini-image.txt
# or: curl -fsSLO https://github.com/alexmill/texMini/releases/download/v0.7.1/texmini-image.txt
texmini --lock --container --container-image "$(cat texmini-image.txt)" paper.tex
```

To cross-check, resolve the version tag yourself. The tag can move; the digest cannot:

```bash
docker buildx imagetools inspect ghcr.io/alexmill/texmini:<version>   # "Digest: sha256:..."
```

Use `--container` with images from 0.7.1 or later. An image runs the texMini it was built with, and earlier images have neither isolated locked builds nor receipts. They also lack the `/etc/texmini/container-image` marker, without which a build never records a container image in `texmini.lock` or a receipt.

## What runs where

The host texMini only plans the run. It resolves the image, resolves `SOURCE_DATE_EPOCH` with its usual rule (environment, then the last git commit, then `0`) because the image has no git, and starts:

```
docker run --rm --init --platform linux/amd64 --user UID:GID \
  --mount type=bind,source=<git toplevel>,target=/work -w /work/<cwd relative path> \
  -e TEXMINI_IN_CONTAINER=1 -e HOME=/tmp -e SOURCE_DATE_EPOCH=... -e FORCE_SOURCE_DATE=1 -e TZ=UTC \
  -e TEXMINI_CONTAINER_IMAGE=... -e TEXMINI_CONTAINER_PLATFORM=... IMAGE --locked --reproducible paper.tex
```

- **Mount.** The project's git toplevel (else the document's directory) is always mounted at `/work`, so in-container paths do not depend on where the checkout lives. Run texMini from inside that directory. Files outside it, such as `../shared` above the repository, are not visible and fail as ordinary missing files.
- **Arguments.** `--container*` options are consumed. Absolute paths under the project become `/work` paths. All other arguments, including latexmk passthrough, are forwarded unchanged.
- **Environment.** Only the variables shown above are passed, plus `TEXMINI_REPOSITORY` when set. Host TeX variables (`TEXINPUTS`, `TEXMFHOME`, ...) and texMini's host paths never enter the container.
- **Ownership and signals.** Files are written as the invoking user. Docker gets `--user UID:GID`. Rootless Podman gets `--userns=keep-id`. Rootless Docker needs no flag, because container root already is the user. On SELinux hosts texMini adds `--security-opt label=disable` and never relabels your tree. `--init` makes Ctrl-C and CI cancellation stop the container. Exit statuses pass through. Engine failures (exit 125–127) are reported as such.
- **Recursion.** The image sets `TEXMINI_IN_CONTAINER=1`, and `--container` is refused inside it.

## State, network, and bundles

- Locked-build state (the package store and the isolated views) lives in `/var/lib/texmini` inside the image. By default it is **ephemeral**: discarded with the container. Each locked build then fetches the snapshot database and any locked packages the baseline lacks. Set `TEXMINI_CONTAINER_STATE` to a volume name or an absolute host directory to keep it between runs. Store entries are content-addressed and verified, so sharing is safe, but use one such location per host user.
- `--bundle PATH` (from `texmini bundle`) mounts the bundle read-only and adds `--network none --pull=never`. The image must already be present locally.
- `--offline` without a bundle needs persistent state that already holds the locked packages. With ephemeral state it fails on the host before starting anything.
- `--container --watch` is not supported.

## Engines

The engine is chosen from `TEXMINI_CONTAINER_ENGINE` (`docker`, `podman`, or a path to one), then `docker`, then `podman`. The `podman-docker` shim is detected. Errors distinguish "no engine installed" from "installed but its daemon is not responding". Both are reported as the `container_unavailable` failure kind.

## Verifying it locally

`TEXMINI_CONTAINER_TESTS=1 uv run python -m unittest tests.test_container_live` performs the following steps:

1. Builds the working tree's image for `linux/amd64`, or for `TEXMINI_CONTAINER_TEST_PLATFORM`.
2. Pushes it to a throwaway registry on `127.0.0.1` to obtain a real digest.
3. Locks once.
4. Builds the paper with `--locked --reproducible --container` in two directories and checks that the PDF hashes match.
5. Builds again from a `--bundle` with no network.

Pass `TEXMINI_CONTAINER_TEST_IMAGE=REGISTRY/IMAGE@sha256:...` to test a published image instead. The ownership assertion only means something on Linux. macOS and Windows engines present every bind-mounted file as the host user.
