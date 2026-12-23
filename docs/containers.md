# Container Builds (`--container`)

Native `uv` + texMini stays the everyday path. `--container` is the opt-in escalation for cross-OS and cross-CPU byte-identity: the same build runs inside a digest-pinned Linux image, so the TeX runtime, the libraries, and the CPU architecture are part of what the lock pins.

```bash
texmini --lock --container --container-image "$(cat texmini-image.txt)" paper.tex
texmini --locked --reproducible --container paper.tex
```

`texmini-image.txt` is attached to every GitHub Release from 0.7.1 on (see [Finding the image for a release](#finding-the-image-for-a-release)).

## Image pinning

- Images are named `[registry[:port]/]path[:tag]@sha256:<64 hex>`. `--lock --container` records the image in `texmini.lock` as `container_image` (digest only, any tag dropped) with `container_platform` (default `linux/amd64`). A native `texmini --lock` keeps an existing pin.
- The platform must be `linux/amd64` or `linux/arm64` (`linux/arm64/v8` is accepted as `linux/arm64`), the platforms texMini's image is built for. Any other value, from `--container-platform` or the lock, is refused on the host before an engine starts.
- `--locked --container` runs only the locked image. It fails before starting a container if the lock has no image, if `--container-image` is a tag, or if `--container-image`/`--container-platform` contradicts the lock (`lock_drift`).
- Unlocked `--container` accepts a tag such as `texmini:dev` with a warning, and `--lock` refuses to record one. texMini never turns a tag into a digest for you. Pass the digest-pinned reference explicitly.
- The image must provide the lock's TeX Live snapshot. Use the image released with the texMini version that wrote the lock.

## Finding the image for a release

A wheel cannot contain its own image's digest, so the release workflow publishes it next to the wheel. From 0.7.1 on, after the multi-architecture `ghcr.io/alexmill/texmini` image (linux/amd64 and linux/arm64) is pushed, the release workflow writes its index digest as one line, `ghcr.io/alexmill/texmini@sha256:<digest>`, to `texmini-image.txt`. It attaches that file to the GitHub Release alongside the distributions and repeats the reference at the top of the release notes. A release is not published without it. To pin the image for the texMini version you use:

```bash
gh release download v0.8.2 --repo alexmill/texMini --pattern texmini-image.txt
# or: curl -fsSLO https://github.com/alexmill/texMini/releases/download/v0.8.2/texmini-image.txt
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
- **Ownership.** Files are written as the invoking user. Rootful Docker and Podman get `--user UID:GID`. Rootless Podman gets `--userns=keep-id`. Rootless Docker needs no flag, because container root already is the user. On SELinux hosts texMini adds `--security-opt label=disable` and never relabels your tree.
- **Exit statuses** pass through. Engine failures (exit 125–127; 64 for Apple `container`) are reported as such.
- **Recursion.** The image sets `TEXMINI_IN_CONTAINER=1`, and `--container` is refused inside it.

## State, network, and bundles

- Locked-build state (the package store and the isolated views) lives in `/var/lib/texmini` inside the image. By default it is **ephemeral**: discarded with the container. Each locked build then fetches the snapshot database and any locked packages the baseline lacks. Set `TEXMINI_CONTAINER_STATE` to a volume name or an absolute host directory (only a directory with Apple `container`) to keep it between runs. Store entries are content-addressed and verified, so sharing is safe, but use one such location per host user.
- `--bundle PATH` (from `texmini bundle`) mounts the bundle read-only and adds `--network none --pull=never`. The image must already be present locally. Apple `container` has no `--pull=never` and mounts a bundle tarball differently; see [Apple `container`](#apple-container).
- `--offline` without a bundle needs persistent state that already holds the locked packages. With ephemeral state it fails on the host before starting anything.
- `--container --watch` is not supported.

## Platform check

From 0.7.2, the texMini inside the image compares the platform the host required (`TEXMINI_CONTAINER_PLATFORM`, from `--container-platform` or the lock) with the machine the container actually runs on. If they differ, it builds nothing and exits 78. This catches an engine that ignores `--platform` or substitutes another architecture. Images from 0.7.1 do not have the check.

Exit status 78 is reserved for this check: from 0.7.2, neither a native build nor the texMini inside the image exits 78 for anything else, and a build whose latexmk exits 78 (for example a project `latexmkrc` doing `exit 78`) exits 1 like any other failed build. The host still cannot tell where a container's 78 came from (an older image passes latexmk's status through), so it reports only what it knows: the build failed, and the container exited with the platform-refusal status. The host passes the 78 through. `texmini verify` reports such a rebuild as failed (`rebuild_failed`, exit 1, with the status in the message), never as inconclusive.

## Interrupting a build

From 0.7.2, Ctrl-C and CI cancellation stop the build and its container promptly. `--init` alone did not do this: the init process passes SIGINT only to the texMini inside the image, and latexmk and TeX kept running.

- **Ctrl-C.** texMini sends SIGINT to the engine CLI. If the engine has not exited after 5 s, texMini sends SIGTERM, and after 10 s more it kills the engine CLI and warns that the container may still be running (`docker ps`, `podman ps`, or `container list` shows it). texMini exits 130. With a 0.7.2 image, the texMini inside stops latexmk and every TeX process it started, so the build ends within about half a second in the live test. In a 0.7.1 image, the texMini inside does not stop TeX on SIGINT, so the build stops at the SIGTERM step, about 5 s after Ctrl-C.
- **SIGTERM and SIGHUP** (macOS and Linux) sent to texMini are forwarded to the engine CLI, which stops the container. texMini exits 143 or 129. Previously a SIGTERM to texMini alone left the container running.
- **Native builds** on macOS and Linux get the same fix: latexmk runs in its own process group, and Ctrl-C, SIGTERM, or SIGHUP stops latexmk and TeX together (SIGTERM to the group, then SIGKILL to whatever is left, within 3 s) instead of leaving TeX running.
- **Limits.** SIGKILL cannot be handled: killing texMini (or its process group) with SIGKILL, or a crash, leaves latexmk and TeX running in their own group, so send SIGTERM first, as `timeout` does by default; that stops everything. For the same reason Ctrl-Z suspends texMini but not TeX.

## Engines

| Engine | Hosts | User mapping | Notes |
| --- | --- | --- | --- |
| `docker` | Linux, macOS, Windows | `--user UID:GID`; none when rootless | Includes Docker Desktop and OrbStack. A `docker` CLI talking to Podman's API socket is driven as Docker. |
| `podman` | Linux, macOS, Windows (`podman machine`) | `--userns=keep-id` when rootless, else `--user UID:GID` | The `podman-docker` shim (a `docker` command that is Podman) is detected and driven as Podman. |
| `container` (Apple) | macOS 26 or later on Apple silicon | `--user UID:GID` | Optional. See [Apple `container`](#apple-container). |

texMini uses `TEXMINI_CONTAINER_ENGINE` (`docker`, `podman`, `container`, or a path to one) if it is set. Otherwise it uses the first of `docker`, `podman`, and (on macOS only) `container` found on `PATH`. Errors distinguish "no engine installed" from "installed but its daemon or services are not responding"; both are reported as the `container_unavailable` failure kind.

The engine is not recorded in `texmini.lock` or in a receipt. The image digest and the platform are the build's identity, and any engine that runs them produces the same PDF: the live test's PDFs are byte-identical between Docker and Apple `container` (tested locally) and between Docker and rootless Podman (checked in CI).

### Docker's classic image store

Docker's classic image store (the default before Docker Engine 29, and still used by some current setups such as OrbStack) keeps one platform per image digest. If it already holds the pinned image for another platform, for example `linux/arm64` on an Apple silicon Mac when the lock requires `linux/amd64`, texMini refuses with a message before starting a container: Docker would otherwise fail to pull the required platform over it (`cannot overwrite digest`) or, without network, could not run it. The check runs only when `docker info` identifies the classic store; with the containerd image store, or when the store cannot be identified, texMini leaves the image to Docker. To fix it, remove the local copy and pull the required platform:

```bash
docker image rm IMAGE@sha256:...
docker pull --platform linux/amd64 IMAGE@sha256:...
```

Or enable the containerd image store (Docker Desktop: Settings > General > Use containerd for pulling and storing images), which keeps every platform of an image.

### Apple `container`

From 0.7.2, texMini can use Apple's [`container`](https://github.com/apple/container) CLI. It is optional and auto-detected last, after Docker and Podman; set `TEXMINI_CONTAINER_ENGINE=container` to prefer it.

- It needs macOS 26 or later on Apple silicon and `container` 1.8.0 or later. Start its services with `container system start`; texMini does not start them.
- Its image store is separate from Docker's. For other builds, texMini pulls the pinned platform (`container image pull --platform`) when it is missing. A `--bundle` or `--offline` build does not pull: texMini refuses it unless the image is already in Apple's store, so pull it first, while online:

  ```bash
  container image pull --platform linux/amd64 "$(cat texmini-image.txt)"
  ```

  Apple's CLI has no never-pull option, so texMini checks that the exact platform variant of the pinned digest is in the store immediately before the run. If the image is removed between that check and `container run`, Apple's `run` pulls it again despite `--network none` (which applies to the container, not to the engine). The digest is still enforced.
- `linux/amd64` images run through Rosetta.
- `TEXMINI_CONTAINER_STATE` must be an absolute host directory. Named volumes are refused, because its volumes are root-owned disks the build user cannot write.
- A single-file bundle (`--bundle paper-bundle.tar`) is hard-linked (or, across file systems, copied) into a fresh private temporary directory outside the project, which is mounted read-only at `/texmini-bundle`; the directory is removed after the run, also after Ctrl-C, SIGTERM, or SIGHUP. This engine mounts only directories with `--mount`, and its `-v FILE` form shares the file's whole parent directory, which emptied `/work` when the bundle sat in the project directory. A bundle directory is mounted read-only directly, as with the other engines.
- On builds with network access, the first DNS lookup in a container took about 5 s in testing.
- It is not exercised in CI, because GitHub's hosted macOS runners cannot run nested virtualization. It was tested locally with `container` 1.8.0 on macOS 27.

### Linux

Docker and Podman work rootful or rootless. Rootless Podman needs no daemon and no root, which is why texMini does not pull and unpack images itself. Daemonless tools tried for that (skopeo with umoci, bubblewrap, Apptainer) changed the image's environment or file ownership, or left nothing that checked the unpacked files against the digest.

On SELinux hosts texMini adds `--security-opt label=disable` (Docker and Podman). That was verified manually on Fedora Cloud 44 with SELinux enforcing and rootless Podman 5.8.1: without the option the container cannot read the project mount, and with it the build succeeds and the PDF matches. The option is required and sufficient, and the argv is unit-tested; CI does not run an SELinux host.

### Windows

Run texMini inside WSL2, with the project in the distribution's own filesystem (for example `~/paper`, not `/mnt/c/...`), and use Docker or Podman from there.

Native Windows Python also works with Docker Desktop in Linux containers mode or with `podman machine`, for projects on a drive letter (for example `C:\Users\you\paper`). Keep Docker Desktop current: 4.44.3 or later fixes CVE-2025-9074. Projects on network or WSL paths (`\\server\share`, `\\wsl$\...`, `\\wsl.localhost\...`) are refused with a message, because the engines cannot share them into a Linux container.

Receipts hash the input bytes, so a checkout that converts line endings produces different hashes than the same sources on Linux or macOS. Add `* text=auto eol=lf` to the project's `.gitattributes`.

Microsoft's WSL container CLI (`wslc`, `container.exe`) is not supported yet. It cannot be tested here, and it has no `--platform` option, so only the in-image platform check would stop it from running another platform.

## Checking the release image

The release workflow attests the provenance of the image it pushes. To check it:

```bash
gh attestation verify "oci://$(cat texmini-image.txt)" --repo alexmill/texMini
```

## Verifying it locally

`TEXMINI_CONTAINER_TESTS=1 uv run python -m unittest tests.test_container_live` runs the live gate with the engine named by `TEXMINI_CONTAINER_ENGINE` (`docker`, `podman`, or `container`; default `docker`):

1. Builds the working tree's image with Docker for `linux/amd64`, or for `TEXMINI_CONTAINER_TEST_PLATFORM`, and pushes it to a throwaway registry on `127.0.0.1` to obtain a real digest.
2. Locks once, then builds the paper with `--locked --reproducible --container` in two directories and checks that the PDF hashes match.
3. Builds again from a `--bundle` with no network and checks that the PDF is the same.
4. Runs a probe with texMini's user mapping and checks that it writes files as the invoking user. With `TEXMINI_CONTAINER_TEST_ROOT_CONTROL=1`, a control without the mapping must also write a root-owned file. CI sets it for rootful Docker; it is opt-in because other hosts legitimately write as another user without the mapping (Docker Desktop for Linux, dockerd with userns-remap, rootless engines, and macOS and Windows engines, which present every bind-mounted file as the host user).
5. Sends SIGINT to texMini during a build that never finishes and checks that it exits 130 within 15 s and leaves no container running.

Pass `TEXMINI_CONTAINER_TEST_IMAGE=REGISTRY/IMAGE@sha256:...` to test an existing image instead; Apple `container` requires it. An image on a plain-HTTP registry at `127.0.0.1` or `localhost` is pulled into Podman's or Apple's store first. `TEXMINI_CONTAINER_TEST_REPORT=PATH` writes a JSON summary (engine, platform, image digest, PDF hashes, SIGINT timing).

CI builds the working tree's image once and runs the gate with rootful Docker and with rootless Podman on Ubuntu 24.04. It then fails unless both report the same image digest and the same PDF hashes. The release workflow runs the gate with Docker against the release candidate image before anything is published.
