"""Offline mirror resilience tests: fallback on transport failure, corrupt primary, and offline refusal."""

from __future__ import annotations

import hashlib
import io
import lzma
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from texmini import model, runtime, view


class _FakeHttpResponse(io.BytesIO):
    def __init__(self, url: str, body: bytes) -> None:
        super().__init__(body)
        self._url = url

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _make_urlopen(routes: dict[str, tuple[int, bytes]], seen: list[str]):
    def fake_urlopen(request, timeout=60):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        seen.append(url)
        status, body = routes.get(url, (404, b"not found"))
        if status >= 400:
            raise urllib.error.HTTPError(url, status, f"HTTP {status}", {}, io.BytesIO(body))
        return _FakeHttpResponse(url, body)

    return fake_urlopen


class MirrorResilienceTest(unittest.TestCase):
    def setUp(self) -> None:
        runtime.clear_verified_tlpdb_cache()

    def tearDown(self) -> None:
        runtime.clear_verified_tlpdb_cache()

    def test_falls_back_when_primary_mirror_returns_http_error(self) -> None:
        payload = lzma.compress(b"name latex\ncategory Package\nrevision 79618\n")
        expected_sha256 = hashlib.sha256(payload).hexdigest()
        expected_sha512 = hashlib.sha512(payload).hexdigest()
        primary = "https://primary.example.org/tlnet"
        backup = "https://backup.example.org/tlnet"
        seen: list[str] = []
        routes = {
            f"{primary}/archive/latex.tar.xz": (404, b"missing"),
            f"{backup}/archive/latex.tar.xz": (200, payload),
        }

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("urllib.request.urlopen", side_effect=_make_urlopen(routes, seen)),
            patch.dict(os.environ, {"TEXMINI_FALLBACK_REPOSITORIES": backup}, clear=False),
        ):
            dest = Path(directory) / "latex.tar.xz"
            view.fetch_artifact(
                primary,
                "archive/latex.tar.xz",
                dest,
                sha256=expected_sha256,
                sha512=expected_sha512,
            )
            self.assertEqual(dest.read_bytes(), payload)
            self.assertEqual(
                seen,
                [f"{primary}/archive/latex.tar.xz", f"{backup}/archive/latex.tar.xz"],
            )

    def test_falls_back_when_primary_mirror_serves_corrupted_bytes(self) -> None:
        good_tlpdb = lzma.compress(b"name latex\ncategory Package\nrevision 79618\n")
        good_sha = hashlib.sha256(good_tlpdb).hexdigest()
        corrupt_tlpdb = lzma.compress(b"name tampered\nrevision 1\n")
        primary = "https://primary.example.org/tlnet"
        backup = "https://backup.example.org/tlnet"
        seen: list[str] = []
        routes = {
            f"{primary}/tlpkg/texlive.tlpdb.xz": (200, corrupt_tlpdb),
            f"{backup}/tlpkg/texlive.tlpdb.xz": (200, good_tlpdb),
        }

        with (
            patch("urllib.request.urlopen", side_effect=_make_urlopen(routes, seen)),
            patch.dict(os.environ, {"TEXMINI_FALLBACK_REPOSITORIES": backup}, clear=False),
        ):
            verified = runtime.verify_repository_tlpdb(
                primary, good_sha, "tlpkg/texlive.tlpdb.xz"
            )
            self.assertTrue(verified)
            self.assertEqual(
                seen,
                [f"{primary}/tlpkg/texlive.tlpdb.xz", f"{backup}/tlpkg/texlive.tlpdb.xz"],
            )

    def test_all_mirrors_corrupt_raises_integrity_error(self) -> None:
        good_sha = "a" * 64
        primary = "https://primary.example.org/tlnet"
        backup = "https://backup.example.org/tlnet"
        seen: list[str] = []
        routes = {
            f"{primary}/tlpkg/texlive.tlpdb.xz": (200, b"bad-1"),
            f"{backup}/tlpkg/texlive.tlpdb.xz": (200, b"bad-2"),
        }

        with (
            patch("urllib.request.urlopen", side_effect=_make_urlopen(routes, seen)),
            patch.dict(os.environ, {"TEXMINI_FALLBACK_REPOSITORIES": backup}, clear=False),
            self.assertRaises(model.IntegrityError) as ctx,
        ):
            runtime.verify_repository_tlpdb(primary, good_sha, "tlpkg/texlive.tlpdb.xz")
        self.assertEqual(ctx.exception.kind, model.FailureKind.INTEGRITY)
        self.assertEqual(len(seen), 2)

    def test_all_mirrors_unreachable_raises_download_failed(self) -> None:
        primary = "https://primary.example.org/tlnet"
        backup = "https://backup.example.org/tlnet"
        seen: list[str] = []
        routes: dict[str, tuple[int, bytes]] = {}

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("urllib.request.urlopen", side_effect=_make_urlopen(routes, seen)),
            patch.dict(os.environ, {"TEXMINI_FALLBACK_REPOSITORIES": backup}, clear=False),
            self.assertRaises(model.DownloadError) as ctx,
        ):
            view.fetch_artifact(primary, "archive/pkg.tar.xz", Path(directory) / "pkg.tar.xz")
        self.assertEqual(ctx.exception.kind, model.FailureKind.DOWNLOAD_FAILED)
        self.assertEqual(len(seen), 2)

    def test_offline_mode_refuses_before_trying_fallbacks(self) -> None:
        primary = "https://primary.example.org/tlnet"
        backup = "https://backup.example.org/tlnet"
        seen: list[str] = []
        routes = {f"{backup}/archive/pkg.tar.xz": (200, b"ok")}

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("urllib.request.urlopen", side_effect=_make_urlopen(routes, seen)),
            patch.dict(
                os.environ,
                {"TEXMINI_OFFLINE": "1", "TEXMINI_FALLBACK_REPOSITORIES": backup},
                clear=False,
            ),
            self.assertRaises(model.OfflineError) as ctx,
        ):
            view.fetch_artifact(primary, "archive/pkg.tar.xz", Path(directory) / "pkg.tar.xz")
        self.assertEqual(ctx.exception.kind, model.FailureKind.DISABLED)
        self.assertEqual(seen, [])

    def test_manifest_parses_optional_fallback_repositories(self) -> None:
        raw = {
            "schema_version": 2,
            "snapshot_id": "tl-2026.08",
            "tinytex_version": "2026.08",
            "repository": "https://primary.example.org/tlnet",
            "fallback_repositories": [
                "https://mirror-a.example.org/tlnet/",
                "https://mirror-b.example.org/tlnet",
            ],
            "tlpdb_sha256": "a" * 64,
            "tlpdb_path": "tlpkg/texlive.tlpdb.xz",
            "assets": {
                "darwin": {"filename": "TinyTeX-1-darwin-v2026.08.tar.xz", "sha256": "1" * 64, "format": "tar.xz"},
                "linux-x86_64": {"filename": "TinyTeX-1-linux-x86_64-v2026.08.tar.xz", "sha256": "2" * 64, "format": "tar.xz"},
                "linux-arm64": {"filename": "TinyTeX-1-linux-arm64-v2026.08.tar.xz", "sha256": "3" * 64, "format": "tar.xz"},
                "linuxmusl-x86_64": {"filename": "TinyTeX-1-linuxmusl-x86_64-v2026.08.tar.xz", "sha256": "4" * 64, "format": "tar.xz"},
                "windows-x86_64": {"filename": "TinyTeX-1-windows-v2026.08.exe", "sha256": "5" * 64, "format": "windows-sfx"},
            },
        }
        manifest = runtime._parse_runtime_manifest(raw)
        self.assertEqual(
            manifest.fallback_repositories,
            ("https://mirror-a.example.org/tlnet", "https://mirror-b.example.org/tlnet"),
        )


if __name__ == "__main__":
    unittest.main()
