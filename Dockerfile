# syntax=docker/dockerfile:1.7

ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:d50fb7611f86d04a3b0471b46d7557818d88983fc3136726336b2a4c657aa30b

FROM ghcr.io/astral-sh/uv:0.11.20@sha256:eaa5f1a3305307aaf9e67fe2bbba1d85ebbb2d8a63bce23af21797bfafbe0f8b AS uv

FROM ${PYTHON_IMAGE} AS python-build

COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml PYPI.md LICENSE ./
COPY src ./src
RUN uv build --wheel --out-dir /dist \
  && uv venv /opt/texmini \
  && uv pip install --python /opt/texmini/bin/python --no-cache /dist/texmini-*.whl

FROM ${PYTHON_IMAGE} AS runtime

RUN apt-get update \
  && apt-get install --yes --no-install-recommends ca-certificates fontconfig ghostscript libncurses6 perl util-linux xz-utils \
  && rm -rf /var/lib/apt/lists/*
COPY --from=python-build /opt/texmini /opt/texmini
COPY --chmod=755 docker-entrypoint.sh /usr/local/bin/texmini-entrypoint

ENV PATH="/opt/texmini/bin:${PATH}" \
  TEXMINI_PACKAGE_MAP=/opt/TinyTeX/.texmini-package-map.json \
  TEXMINI_TINYTEX_ROOT=/opt/TinyTeX

# The runtime stays writable for adaptive (unlocked) builds as any --user, but the
# pristine baseline record captured at install time is read-only: locked builds
# compose their isolated TeX views from it.
RUN texmini install-tinytex \
  && test -f /opt/TinyTeX/.texmini-baseline/baseline.json \
  && chmod -R a+rwX /opt/TinyTeX \
  && chmod -R a-w /opt/TinyTeX/.texmini-baseline \
  && install -d -m 1777 /var/lib/texmini \
  && install -d -m 755 /etc/texmini \
  && printf 'texmini container image\n' > /etc/texmini/container-image \
  && chmod 444 /etc/texmini/container-image

# /etc/texmini/container-image (root-owned, read-only) marks texMini's own image:
# with Linux and TEXMINI_IN_CONTAINER=1 it is required before a build records
# the container image in texmini.lock or a receipt. It guards against accidental
# claims; `texmini verify` rebuilding in the recorded image is the proof.

# Locked-build state (package store, views) lives in /var/lib/texmini: ephemeral
# with --rm, or a volume/host directory mounted there (TEXMINI_CONTAINER_STATE).
# TEXMINI_IN_CONTAINER stops `texmini --container` from recursing.
ENV HOME=/tmp \
  TEXMINI_STATE_DIR=/var/lib/texmini \
  TEXMINI_IN_CONTAINER=1

WORKDIR /work
ENTRYPOINT ["texmini-entrypoint"]
