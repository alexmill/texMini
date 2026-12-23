#!/usr/bin/env python3
"""Freeze a TeX Live `tlnet` snapshot to Cloudflare R2 (or S3) and update runtime_manifest.json.

For canonical annual TeX Live freezes, sync directly from TUG's permanent
``tlnet-final`` archive (for example
``rsync://tug.org/historic/systems/texlive/<YEAR>/tlnet-final/``) so the hosted
R2 mirror serves as a fast CDN cache backed by a permanent institutional archive.
When advancing to a new ``snapshot_id``, the previous default snapshot pin is
preserved under ``snapshots`` in ``runtime_manifest.json`` so one current
texMini continues to build and verify historical ``texmini.lock`` files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import lzma
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from texmini._download import download  # noqa: E402
from texmini.runtime import (  # noqa: E402
    ALLOWED_TLPDB_PATHS,
    DEFAULT_TLPDB_PATH,
    TINYTEX_RELEASE_BASE,
    _parse_runtime_manifest,
)

DEFAULT_PUBLIC_BASE_URL = "https://tmnet.alexmiller.phd"
DEFAULT_MANIFEST = ROOT / "src" / "texmini" / "runtime_manifest.json"
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
CHUNK_SIZE = 1024 * 1024
# TinyTeX installs with option_doc 0 / option_src 0, so its tlmgr never requests
# a package's `<pkg>.doc.tar.xz` or `<pkg>.source.tar.xz` container.
DOC_SRC_SUFFIXES = (".doc.tar.xz", ".source.tar.xz")
DOC_SRC_GLOBS = tuple(f"*{suffix}" for suffix in DOC_SRC_SUFFIXES)


def is_doc_src_archive(filename: str) -> bool:
    """Return True for archives skipped by --exclude-doc-src (exact suffix match)."""
    return filename.endswith(DOC_SRC_SUFFIXES)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def verify_local_tlnet(tlnet_dir: Path, tlpdb_path: str) -> str:
    if tlpdb_path not in ALLOWED_TLPDB_PATHS:
        raise ValueError(
            f"Unsupported tlpdb_path {tlpdb_path!r}; expected one of {sorted(ALLOWED_TLPDB_PATHS)}"
        )
    db_file = tlnet_dir / tlpdb_path
    if not db_file.is_file():
        raise FileNotFoundError(
            f"Expected TeX Live package database at {db_file} (did you sync tlpkg/?)"
        )
    archive_dir = tlnet_dir / "archive"
    if not archive_dir.is_dir() or not any(archive_dir.glob("*.tar.xz")):
        raise FileNotFoundError(
            f"Expected TeX Live package archives (*.tar.xz) under {archive_dir}"
        )
    return sha256_file(db_file)


def verify_archives(
    tlnet_dir: Path, tlpdb_path: str, *, exclude_doc_src: bool = False
) -> None:
    """Check every container before publishing to a write-once prefix.

    With ``exclude_doc_src`` the documentation and source containers are neither
    required nor checked (they are not uploaded), but every main and platform
    container must still be present and verified, and none of them may match the
    excluded suffixes, since the upload filter would silently drop it.
    """
    database = tlnet_dir / tlpdb_path
    contents = database.read_bytes()
    if database.suffix == ".xz":
        contents = lzma.decompress(contents)
        if contents != database.with_suffix("").read_bytes():
            raise ValueError("The plain and compressed TeX Live databases disagree.")

    archive = tlnet_dir / "archive"
    remaining = {path.name for path in archive.glob("*.tar.xz")}
    if exclude_doc_src:
        remaining = {name for name in remaining if not is_doc_src_archive(name)}
    suffixes = {
        "containerchecksum": "",
        "doccontainerchecksum": ".doc",
        "srccontainerchecksum": ".source",
    }
    for line in contents.decode().splitlines():
        field, _, value = line.partition(" ")
        if field == "name":
            package = value
        elif field in suffixes:
            filename = f"{package}{suffixes[field]}.tar.xz"
            if exclude_doc_src:
                if field != "containerchecksum":
                    continue
                if is_doc_src_archive(filename):
                    raise ValueError(
                        f"--exclude-doc-src would drop required archive {filename}"
                    )
            if filename not in remaining:
                raise ValueError(f"Missing TeX Live archive: {filename}")
            remaining.remove(filename)
            digest = hashlib.sha512()
            with (archive / filename).open("rb") as handle:
                while chunk := handle.read(CHUNK_SIZE):
                    digest.update(chunk)
            if digest.hexdigest() != value:
                raise ValueError(f"SHA-512 mismatch for {filename}")
    if remaining:
        raise ValueError(f"Unexpected archive outside the TeX Live database: {min(remaining)}")


def sync_upstream_tlnet(
    source_rsync_url: str,
    destination: Path,
    *,
    dry_run: bool,
    exclude_doc_src: bool = False,
) -> None:
    if shutil.which("rsync") is None:
        raise RuntimeError("rsync is required when using --source.")
    destination.mkdir(parents=True, exist_ok=True)
    source = source_rsync_url.rstrip("/") + "/"
    command = [
        "rsync",
        "-a",
        "--copy-links",
        "--delete",
        "--include=tlpkg/",
        "--include=tlpkg/texlive.tlpdb*",
        "--include=archive/",
        # CTAN also exposes a revisioned alias for every network container.
        "--exclude=archive/*.r[0-9]*.tar.xz",
        *(
            [f"--exclude=archive/{pattern}" for pattern in DOC_SRC_GLOBS]
            if exclude_doc_src
            else []
        ),
        "--include=archive/*.tar.xz",
        "--exclude=*",
        source,
        os.fspath(destination) + "/",
    ]
    print("+", " ".join(command))
    if not dry_run:
        subprocess.run(command, check=True)


def stage_tinytex_assets(
    manifest_data: dict[str, object], destination: Path, *, dry_run: bool
) -> None:
    tinytex_version = str(manifest_data["tinytex_version"])
    assets = manifest_data["assets"]
    assert isinstance(assets, dict)
    destination.mkdir(parents=True, exist_ok=True)
    for platform_key, raw_asset in assets.items():
        assert isinstance(raw_asset, dict)
        filename = str(raw_asset["filename"])
        expected_sha256 = str(raw_asset["sha256"])
        target = destination / filename
        if target.is_file() and sha256_file(target) == expected_sha256:
            print(f"Reusing verified {filename} ({platform_key})")
            continue
        url = f"{TINYTEX_RELEASE_BASE}/v{tinytex_version}/{filename}"
        print(f"Downloading {url} -> {target}")
        if not dry_run:
            download(url, target, expected_sha256=expected_sha256)


def _select_uploader(choice: str) -> str:
    if choice != "auto":
        if shutil.which(choice) is None:
            raise RuntimeError(f"Requested uploader '{choice}' was not found on PATH.")
        return choice
    for candidate in ("aws", "rclone"):
        if shutil.which(candidate) is not None:
            return candidate
    raise RuntimeError(
        "Neither 'aws' (AWS CLI) nor 'rclone' was found on PATH. "
        "Install one of them or pass --skip-upload."
    )


def upload_directory(
    local_dir: Path,
    *,
    uploader: str,
    bucket: str,
    prefix: str,
    endpoint: str | None,
    rclone_remote: str,
    cache_control: str | None,
    dry_run: bool,
    exclude: tuple[str, ...] = (),
) -> None:
    normalized_prefix = prefix.strip("/")
    if uploader == "aws":
        target = f"s3://{bucket}/{normalized_prefix}"
        command = ["aws", "s3", "sync", os.fspath(local_dir), target, "--no-progress"]
        if endpoint:
            command.extend(["--endpoint-url", endpoint])
        if cache_control:
            command.extend(["--cache-control", cache_control])
        for pattern in exclude:
            command.extend(["--exclude", pattern])
    elif uploader == "rclone":
        target = f"{rclone_remote}:{bucket}/{normalized_prefix}"
        command = [
            "rclone", "copy", os.fspath(local_dir), target,
            "--immutable", "--checksum", "--transfers", "32", "--checkers", "32",
        ]
        if cache_control:
            command.extend(["--header-upload", f"Cache-Control: {cache_control}"])
        for pattern in exclude:
            command.extend(["--exclude", pattern])
    else:
        raise ValueError(f"Unsupported uploader: {uploader}")

    print("+", " ".join(command))
    if not dry_run:
        subprocess.run(command, check=True)


def _snapshot_record(entry: dict[str, object]) -> dict[str, object]:
    """Extract the portable per-snapshot fields for the append-only ``snapshots`` map."""
    keys = (
        "snapshot_id",
        "tinytex_version",
        "repository",
        "tlpdb_sha256",
        "tlpdb_path",
        "asset_base_url",
        "assets",
    )
    return {key: entry[key] for key in keys if key in entry}


def build_updated_manifest(
    existing_manifest: dict[str, object],
    *,
    snapshot_id: str,
    tinytex_version: str | None,
    repository_url: str,
    tlpdb_sha256: str,
    tlpdb_path: str,
    asset_base_url: str | None,
) -> dict[str, object]:
    updated = json.loads(json.dumps(existing_manifest))
    previous_snapshots: dict[str, object] = {}
    if isinstance(existing_manifest.get("snapshots"), dict):
        previous_snapshots = json.loads(json.dumps(existing_manifest["snapshots"]))
    previous_id = existing_manifest.get("snapshot_id")
    if isinstance(previous_id, str) and previous_id != snapshot_id:
        previous_snapshots[previous_id] = json.loads(
            json.dumps(_snapshot_record(existing_manifest))
        )
    previous_snapshots.pop(snapshot_id, None)

    updated["schema_version"] = 2
    updated["snapshot_id"] = snapshot_id
    if tinytex_version is not None:
        updated["tinytex_version"] = tinytex_version
    updated["repository"] = repository_url.rstrip("/")
    updated["tlpdb_sha256"] = tlpdb_sha256
    updated["tlpdb_path"] = tlpdb_path
    updated["asset_base_url"] = (
        asset_base_url.rstrip("/") if asset_base_url is not None else None
    )
    if previous_snapshots:
        updated["snapshots"] = previous_snapshots
    else:
        updated.pop("snapshots", None)
    # Validate against texMini's authoritative runtime manifest parser before writing.
    _parse_runtime_manifest(updated)
    return updated


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Freeze a TeX Live tlnet snapshot to Cloudflare R2 (or any S3 bucket), "
            "compute tlpdb_sha256, and update src/texmini/runtime_manifest.json."
        )
    )
    parser.add_argument(
        "--snapshot-id",
        required=True,
        help="Immutable snapshot identifier, e.g. tl-2026.08",
    )
    parser.add_argument(
        "--local-tlnet",
        type=Path,
        help="Path to an already-staged local tlnet directory.",
    )
    parser.add_argument(
        "--source",
        help="Upstream rsync mirror URL, e.g. rsync://tug.org/historic/systems/texlive/2026/tlnet-final/",
    )
    parser.add_argument(
        "--staging-dir",
        type=Path,
        default=Path("tmp/tlnet-staging"),
        help="Working directory used when syncing --source or --mirror-tinytex-assets.",
    )
    parser.add_argument(
        "--tinytex-version",
        help="Override tinytex_version (defaults to current manifest value).",
    )
    parser.add_argument(
        "--tlpdb-path",
        default=DEFAULT_TLPDB_PATH,
        choices=sorted(ALLOWED_TLPDB_PATHS),
        help="Relative path of the pinned TLPDB file inside tlnet.",
    )
    parser.add_argument(
        "--public-base-url",
        default=DEFAULT_PUBLIC_BASE_URL,
        help=f"Public HTTPS base URL serving the bucket (default: {DEFAULT_PUBLIC_BASE_URL}).",
    )
    parser.add_argument(
        "--r2-bucket",
        help="Cloudflare R2 (or S3) bucket name, e.g. texmini-tlnet.",
    )
    parser.add_argument(
        "--r2-endpoint",
        help="S3-compatible endpoint URL, e.g. https://<ACCOUNT_ID>.r2.cloudflarestorage.com",
    )
    parser.add_argument(
        "--rclone-remote",
        default="r2",
        help="rclone remote name when --uploader rclone is used (default: r2).",
    )
    parser.add_argument(
        "--uploader",
        choices=("auto", "aws", "rclone"),
        default="auto",
        help="Upload CLI to use (default: auto).",
    )
    parser.add_argument(
        "--mirror-tinytex-assets",
        action="store_true",
        help="Also download, verify, and upload the 5 TinyTeX baseline assets and set asset_base_url.",
    )
    parser.add_argument(
        "--exclude-doc-src",
        action="store_true",
        help=(
            "Skip <pkg>.doc.tar.xz and <pkg>.source.tar.xz archives (never fetched by "
            "TinyTeX's option_doc 0 / option_src 0) when syncing, verifying and uploading."
        ),
    )
    parser.add_argument(
        "--skip-upload",
        action="store_true",
        help="Compute tlpdb_sha256 and update the manifest without uploading to R2/S3.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help=f"Path to runtime_manifest.json (default: {DEFAULT_MANIFEST}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print actions without uploading or modifying the manifest.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.local_tlnet and not args.source:
        raise SystemExit("Error: specify either --local-tlnet PATH or --source RSYNC_URL.")
    if not args.skip_upload and not args.r2_bucket:
        raise SystemExit("Error: specify --r2-bucket BUCKET or pass --skip-upload.")

    manifest_path: Path = args.manifest
    existing_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    if args.local_tlnet:
        tlnet_dir = args.local_tlnet
    else:
        tlnet_dir = args.staging_dir / args.snapshot_id / "tlnet"
        sync_upstream_tlnet(
            args.source,
            tlnet_dir,
            dry_run=args.dry_run,
            exclude_doc_src=args.exclude_doc_src,
        )

    tlpdb_sha256 = (
        "0" * 64
        if args.dry_run and not (tlnet_dir / args.tlpdb_path).is_file()
        else verify_local_tlnet(tlnet_dir, args.tlpdb_path)
    )
    print(f"Computed {args.tlpdb_path} SHA-256: {tlpdb_sha256}")

    base = args.public_base_url.rstrip("/")
    snapshot_prefix = f"snapshots/{args.snapshot_id}"
    repository_url = f"{base}/{snapshot_prefix}/tlnet"
    asset_base_url: str | None = None

    tinytex_dir = args.staging_dir / args.snapshot_id / "tinytex"
    if args.mirror_tinytex_assets:
        stage_tinytex_assets(existing_manifest, tinytex_dir, dry_run=args.dry_run)
        asset_base_url = f"{base}/{snapshot_prefix}/tinytex"

    if not args.skip_upload:
        if not args.dry_run:
            verify_archives(
                tlnet_dir, args.tlpdb_path, exclude_doc_src=args.exclude_doc_src
            )
        uploader = _select_uploader(args.uploader)
        upload_directory(
            tlnet_dir / "archive",
            uploader=uploader,
            bucket=args.r2_bucket,
            prefix=f"{snapshot_prefix}/tlnet/archive",
            endpoint=args.r2_endpoint,
            rclone_remote=args.rclone_remote,
            cache_control=IMMUTABLE_CACHE_CONTROL,
            dry_run=args.dry_run,
            exclude=DOC_SRC_GLOBS if args.exclude_doc_src else (),
        )
        upload_directory(
            tlnet_dir / "tlpkg",
            uploader=uploader,
            bucket=args.r2_bucket,
            prefix=f"{snapshot_prefix}/tlnet/tlpkg",
            endpoint=args.r2_endpoint,
            rclone_remote=args.rclone_remote,
            cache_control=IMMUTABLE_CACHE_CONTROL,
            dry_run=args.dry_run,
        )
        if args.mirror_tinytex_assets:
            upload_directory(
                tinytex_dir,
                uploader=uploader,
                bucket=args.r2_bucket,
                prefix=f"{snapshot_prefix}/tinytex",
                endpoint=args.r2_endpoint,
                rclone_remote=args.rclone_remote,
                cache_control=IMMUTABLE_CACHE_CONTROL,
                dry_run=args.dry_run,
            )

    updated = build_updated_manifest(
        existing_manifest,
        snapshot_id=args.snapshot_id,
        tinytex_version=args.tinytex_version,
        repository_url=repository_url,
        tlpdb_sha256=tlpdb_sha256,
        tlpdb_path=args.tlpdb_path,
        asset_base_url=asset_base_url,
    )
    serialized = json.dumps(updated, indent=2) + "\n"
    if args.dry_run:
        print(f"Dry run: would write {manifest_path}:")
        print(serialized)
        return 0

    manifest_path.write_text(serialized, encoding="utf-8")
    print(f"Updated {manifest_path} for snapshot {args.snapshot_id}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
