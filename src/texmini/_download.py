from __future__ import annotations

import hashlib
import http.client
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from texmini import __version__

from ._trace import span
from .model import (
    DownloadError,
    FailureKind,
    IntegrityError,
    InvalidArgumentsError,
    OfflineError,
    TexMiniError,
)

CHUNK_SIZE = 1024 * 1024
DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_TIMEOUT = 60
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
OFFLINE_ENVIRONMENT_VARIABLE = "TEXMINI_OFFLINE"


def offline_enabled() -> bool:
    """True when texMini must not use the network (--offline, --bundle).

    This module is texMini's only network chokepoint. The flag lives in the
    environment so the tlmgr download helper (``python -m texmini._download``)
    inherits it in subprocesses.
    """
    return os.environ.get(OFFLINE_ENVIRONMENT_VARIABLE, "").strip() == "1"


def _refuse_offline(url: str) -> None:
    if offline_enabled():
        raise OfflineError(
            f"Error: texMini is running offline (--offline or --bundle) and refused "
            f"to download {_safe_url(url)}."
        )


def _allow_local_http(parsed) -> bool:
    return (
        os.environ.get("TEXMINI_ALLOW_LOCAL_HTTP") == "1"
        and parsed.scheme.lower() == "http"
        and (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
    )


def _safe_url(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path, parsed.query, ""))


def _validate_download_url(url: str) -> None:
    parsed = urlsplit(url)
    scheme_ok = parsed.scheme.lower() == "https" or _allow_local_http(parsed)
    if not scheme_ok or not parsed.hostname:
        raise InvalidArgumentsError(
            f"Error: texMini refuses a non-HTTPS download URL: {_safe_url(url)}"
        )
    if parsed.username is not None or parsed.password is not None:
        raise InvalidArgumentsError(
            "Error: texMini refuses credentials in a download URL: "
            f"{_safe_url(url)}"
        )


def _download_once(
    url: str,
    destination: Path,
    expected_sha256: str | None,
    display_name: str,
    expected_sha512: str | None = None,
) -> None:
    _refuse_offline(url)
    parsed = urlsplit(url)
    category = "runtime_archive" if display_name.startswith("TinyTeX") else "texlive"
    with span(
        "download_and_sha256",
        category=category,
        host=parsed.hostname or "",
        asset=display_name,
        checksum_required=expected_sha256 is not None,
    ) as trace:
        request = urllib.request.Request(
            url, headers={"User-Agent": f"texmini/{__version__}"}
        )
        checksum = hashlib.sha256()
        checksum512 = hashlib.sha512() if expected_sha512 is not None else None
        downloaded = 0
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT) as response:
            _validate_download_url(response.geturl())
            with destination.open("wb") as output:
                while chunk := response.read(CHUNK_SIZE):
                    output.write(chunk)
                    checksum.update(chunk)
                    if checksum512 is not None:
                        checksum512.update(chunk)
                    downloaded += len(chunk)
        trace["response_body_bytes"] = downloaded
        if expected_sha256 is not None and checksum.hexdigest() != expected_sha256:
            trace["checksum_verified"] = False
            raise IntegrityError(
                f"Error: SHA-256 integrity check failed for {display_name}."
            )
        if checksum512 is not None and checksum512.hexdigest() != expected_sha512:
            trace["checksum_verified"] = False
            raise IntegrityError(
                f"Error: SHA-512 integrity check failed for {display_name}."
            )
        trace["checksum_verified"] = (
            expected_sha256 is not None or expected_sha512 is not None
        )


def download(
    url: str,
    destination: Path | str,
    expected_sha256: str | None = None,
    *,
    expected_sha512: str | None = None,
) -> None:
    _validate_download_url(url)
    _refuse_offline(url)

    output_path = None if os.fspath(destination) == "-" else Path(destination)
    display_name = (
        output_path.name if output_path is not None else url.rsplit("/", 1)[-1]
    )
    temporary_parent = output_path.parent if output_path is not None else None
    if temporary_parent is not None:
        temporary_parent.mkdir(parents=True, exist_ok=True)

    last_error: BaseException | None = None
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        temporary_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix=".texmini-download-",
                dir=temporary_parent,
                delete=False,
            ) as temporary:
                temporary_name = temporary.name
            temporary_path = Path(temporary_name)
            _download_once(
                url, temporary_path, expected_sha256, display_name, expected_sha512
            )
            if output_path is None:
                with temporary_path.open("rb") as source:
                    shutil.copyfileobj(source, sys.stdout.buffer, CHUNK_SIZE)
                sys.stdout.buffer.flush()
                temporary_path.unlink()
            else:
                os.replace(temporary_path, output_path)
            return
        except TexMiniError:
            if temporary_name is not None:
                Path(temporary_name).unlink(missing_ok=True)
            raise
        except urllib.error.HTTPError as error:
            if temporary_name is not None:
                Path(temporary_name).unlink(missing_ok=True)
            last_error = error
            if error.code < 500 or attempt == DOWNLOAD_ATTEMPTS:
                break
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
        ) as error:
            if temporary_name is not None:
                Path(temporary_name).unlink(missing_ok=True)
            last_error = error
            if attempt == DOWNLOAD_ATTEMPTS:
                break
        time.sleep(attempt)

    detail = (
        last_error
        if isinstance(last_error, urllib.error.HTTPError)
        else getattr(last_error, "reason", last_error)
    )
    raise DownloadError(f"Error: Download failed for {_safe_url(url)}: {detail}")


def _expected_tlpdb_sha256_for_url(url: str) -> str | None:
    expected_sha256 = os.environ.get("TEXMINI_EXPECTED_TLPDB_SHA256")
    expected_path = os.environ.get("TEXMINI_EXPECTED_TLPDB_PATH")
    if not expected_sha256 or not expected_path:
        return None
    normalized_expected = "/" + expected_path.lstrip("/")
    url_path = urlsplit(url).path.rstrip("/")
    if url_path.endswith(normalized_expected):
        return expected_sha256
    # tlmgr retries the plain database if downloading or unpacking the XZ copy fails.
    if url_path.endswith(("/tlpkg/texlive.tlpdb", "/tlpkg/texlive.tlpdb.xz")):
        raise IntegrityError(f"Error: Refusing unpinned TeX Live database: {_safe_url(url)}")
    return None


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 2:
        print(
            "Usage: uv run python -m texmini._download DESTINATION URL",
            file=sys.stderr,
        )
        return 2
    destination, url = argv
    try:
        expected_sha256 = _expected_tlpdb_sha256_for_url(url)
        download(url, destination, expected_sha256=expected_sha256)
    except TexMiniError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
