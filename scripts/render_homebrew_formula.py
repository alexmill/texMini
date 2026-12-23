#!/usr/bin/env python3
"""Render a pinned Homebrew formula (`Formula/texmini.rb`) from uv.lock and release metadata."""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCK = ROOT / "uv.lock"
DEFAULT_OUTPUT = ROOT / "packaging" / "homebrew" / "texmini.rb"
PYPI_SDIST_TEMPLATE = (
    "https://files.pythonhosted.org/packages/source/t/texmini/texmini-{version}.tar.gz"
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_uv_lock_sdist(lock_path: Path, package_name: str) -> tuple[str, str]:
    """Return ``(sdist_url, sha256)`` for ``package_name`` from ``uv.lock``."""
    text = lock_path.read_text(encoding="utf-8")
    in_package = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "[[package]]":
            in_package = False
            continue
        if stripped == f'name = "{package_name}"':
            in_package = True
            continue
        if in_package and stripped.startswith("sdist = "):
            url_match = re.search(r'url\s*=\s*"([^"]+)"', stripped)
            hash_match = re.search(r'hash\s*=\s*"sha256:([0-9a-f]{64})"', stripped)
            if url_match and hash_match:
                return url_match.group(1), hash_match.group(1)
    raise ValueError(f"Could not find pinned sdist URL and SHA-256 for {package_name!r} in {lock_path}.")


def render_formula(
    *,
    version: str,
    sdist_sha256: str,
    pygments_url: str,
    pygments_sha256: str,
    sdist_url: str | None = None,
    python_formula: str = "python@3.12",
) -> str:
    if VERSION_RE.fullmatch(version) is None:
        raise ValueError(f"Invalid version {version!r}; expected MAJOR.MINOR.PATCH.")
    if SHA256_RE.fullmatch(sdist_sha256) is None:
        raise ValueError("sdist_sha256 must be 64 lowercase hexadecimal digits.")
    if SHA256_RE.fullmatch(pygments_sha256) is None:
        raise ValueError("pygments_sha256 must be 64 lowercase hexadecimal digits.")
    url = sdist_url or PYPI_SDIST_TEMPLATE.format(version=version)
    if not url.startswith("https://"):
        raise ValueError(f"Formula URL must use HTTPS: {url}")
    if not pygments_url.startswith("https://"):
        raise ValueError(f"Pygments resource URL must use HTTPS: {pygments_url}")

    return f'''class Texmini < Formula
  include Language::Python::Virtualenv

  desc "Real TeX Live without distribution management for humans and AI agents"
  homepage "https://github.com/alexmill/texMini"
  url "{url}"
  sha256 "{sdist_sha256}"
  license "MIT"

  depends_on "{python_formula}"

  resource "pygments" do
    url "{pygments_url}"
    sha256 "{pygments_sha256}"
  end

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match version.to_s, shell_output("#{{bin}}/texmini --version")
    assert_match "Usage: texmini", shell_output("#{{bin}}/texmini --help")
  end
end
'''


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Render a pinned Homebrew formula for texMini."
    )
    parser.add_argument("--version", help="Release version (e.g. 0.8.1).")
    parser.add_argument(
        "--sdist",
        type=Path,
        help="Path to texmini-<version>.tar.gz to compute SHA-256 (and infer version).",
    )
    parser.add_argument("--sha256", help="Explicit SHA-256 of the PyPI sdist tarball.")
    parser.add_argument("--url", help="Override sdist URL (defaults to PyPI source URL).")
    parser.add_argument(
        "--lock",
        type=Path,
        default=DEFAULT_LOCK,
        help=f"Path to uv.lock for pinned Pygments digest (default: {DEFAULT_LOCK}).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Output formula path, or '-' for stdout (default: {DEFAULT_OUTPUT}).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    version = args.version
    sdist_sha256 = args.sha256
    if args.sdist is not None:
        if not args.sdist.is_file():
            raise SystemExit(f"Error: sdist file not found: {args.sdist}")
        if version is None:
            match = re.fullmatch(r"texmini-([0-9]+\.[0-9]+\.[0-9]+)\.tar\.gz", args.sdist.name)
            if not match:
                raise SystemExit(
                    f"Error: could not infer version from {args.sdist.name}; pass --version."
                )
            version = match.group(1)
        if sdist_sha256 is None:
            sdist_sha256 = sha256_file(args.sdist)

    if not version or not sdist_sha256:
        raise SystemExit("Error: provide --sdist PATH or both --version and --sha256.")

    pygments_url, pygments_sha256 = parse_uv_lock_sdist(args.lock, "pygments")
    formula = render_formula(
        version=version,
        sdist_sha256=sdist_sha256,
        pygments_url=pygments_url,
        pygments_sha256=pygments_sha256,
        sdist_url=args.url,
    )
    if str(args.output) == "-":
        sys.stdout.write(formula)
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(formula, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
