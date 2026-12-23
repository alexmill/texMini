from __future__ import annotations

import hashlib
import io
import json
import lzma
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import sync_tlnet_snapshot
from texmini import runtime


def _write_tlnet(tlnet: Path, packages: dict[str, tuple[str, ...]]) -> None:
    """Write archives plus a plain and compressed TLPDB listing their SHA-512 digests."""
    archive = tlnet / "archive"
    archive.mkdir(parents=True)
    database = tlnet / "tlpkg" / "texlive.tlpdb"
    database.parent.mkdir(parents=True)
    fields = {"": "", ".doc": "doc", ".source": "src"}
    entries: list[str] = []
    for package, suffixes in packages.items():
        entries.append(f"name {package}")
        for suffix in suffixes:
            payload = f"{package}{suffix}".encode()
            (archive / f"{package}{suffix}.tar.xz").write_bytes(payload)
            digest = hashlib.sha512(payload).hexdigest()
            entries.append(f"{fields[suffix]}containerchecksum {digest}")
        entries.append("")
    database.write_bytes("\n".join(entries).encode())
    database.with_suffix(".tlpdb.xz").write_bytes(lzma.compress(database.read_bytes()))


class ExcludeDocSrcTest(unittest.TestCase):
    def test_suffix_rule_matches_only_doc_and_source_containers(self) -> None:
        excluded = ["tikz.doc.tar.xz", "pgf.source.tar.xz", "pdftex.windows.doc.tar.xz"]
        kept = [
            "pgf.tar.xz",
            "pdftex.x86_64-linux.tar.xz",
            "texlive.infra.universal-darwin.tar.xz",
            "docmfp.tar.xz",
            "foo.docs.tar.xz",
            "bar-source.tar.xz",
            "baz.sourcecode.tar.xz",
            "doc.tar.xz",
        ]
        for name in excluded:
            self.assertTrue(sync_tlnet_snapshot.is_doc_src_archive(name), name)
        for name in kept:
            self.assertFalse(sync_tlnet_snapshot.is_doc_src_archive(name), name)

    def test_verify_archives_skips_doc_src_only_when_requested(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tlnet = Path(directory)
            _write_tlnet(
                tlnet,
                {
                    "pgf": ("", ".doc", ".source"),
                    "pdftex.x86_64-linux": ("",),
                    "docmfp": ("", ".doc"),
                },
            )
            archive = tlnet / "archive"
            path = runtime.DEFAULT_TLPDB_PATH
            sync_tlnet_snapshot.verify_archives(tlnet, path)
            sync_tlnet_snapshot.verify_archives(tlnet, path, exclude_doc_src=True)

            # A trimmed snapshot verifies with the flag; the default still requires everything.
            (archive / "pgf.doc.tar.xz").unlink()
            (archive / "pgf.source.tar.xz").unlink()
            (archive / "docmfp.doc.tar.xz").unlink()
            sync_tlnet_snapshot.verify_archives(tlnet, path, exclude_doc_src=True)
            with self.assertRaisesRegex(ValueError, "Missing TeX Live archive: pgf.doc"):
                sync_tlnet_snapshot.verify_archives(tlnet, path)

            # Main and platform containers are still required and checksummed.
            (archive / "pdftex.x86_64-linux.tar.xz").write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "SHA-512 mismatch"):
                sync_tlnet_snapshot.verify_archives(tlnet, path, exclude_doc_src=True)
            (archive / "pdftex.x86_64-linux.tar.xz").unlink()
            with self.assertRaisesRegex(ValueError, "Missing TeX Live archive"):
                sync_tlnet_snapshot.verify_archives(tlnet, path, exclude_doc_src=True)

    def test_flag_refuses_a_main_container_hidden_by_the_suffix_filter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tlnet = Path(directory)
            _write_tlnet(tlnet, {"weird.doc": ("",)})
            with self.assertRaisesRegex(ValueError, "would drop required archive weird.doc"):
                sync_tlnet_snapshot.verify_archives(
                    tlnet, runtime.DEFAULT_TLPDB_PATH, exclude_doc_src=True
                )

    def test_rsync_and_upload_commands_carry_the_filter_only_with_the_flag(self) -> None:
        def run(**flag: bool) -> list[list[str]]:
            with (
                patch.object(sync_tlnet_snapshot.shutil, "which", return_value="/bin/x"),
                patch.object(sync_tlnet_snapshot.subprocess, "run") as runner,
                redirect_stdout(io.StringIO()),
                tempfile.TemporaryDirectory() as directory,
            ):
                sync_tlnet_snapshot.sync_upstream_tlnet(
                    "rsync://example.invalid/tlnet", Path(directory), dry_run=False, **flag
                )
                exclude = sync_tlnet_snapshot.DOC_SRC_GLOBS if flag else ()
                for uploader in ("aws", "rclone"):
                    sync_tlnet_snapshot.upload_directory(
                        Path(directory),
                        uploader=uploader,
                        bucket="bucket",
                        prefix="snapshots/x/tlnet/archive",
                        endpoint=None,
                        rclone_remote="r2",
                        cache_control=None,
                        dry_run=False,
                        exclude=exclude,
                    )
                return [call.args[0] for call in runner.call_args_list]

        default = run()
        self.assertFalse(any("doc" in arg or "source" in arg for cmd in default for arg in cmd))

        rsync, aws, rclone = run(exclude_doc_src=True)
        include = rsync.index("--include=archive/*.tar.xz")
        for pattern in ("*.doc.tar.xz", "*.source.tar.xz"):
            # rsync is first-match-wins, so the exclude must precede the archive include.
            self.assertLess(rsync.index(f"--exclude=archive/{pattern}"), include)
            for command in (aws, rclone):
                position = command.index(pattern)
                self.assertEqual(command[position - 1], "--exclude")

    def test_main_passes_flag_to_verification_and_archive_upload_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tlnet = Path(directory) / "tlnet"
            _write_tlnet(tlnet, {"pgf": ("", ".doc", ".source")})
            manifest = Path(directory) / "runtime_manifest.json"
            manifest.write_bytes(sync_tlnet_snapshot.DEFAULT_MANIFEST.read_bytes())
            with (
                patch.object(sync_tlnet_snapshot, "_select_uploader", return_value="rclone"),
                patch.object(sync_tlnet_snapshot, "upload_directory") as upload,
                patch.object(
                    sync_tlnet_snapshot,
                    "verify_archives",
                    wraps=sync_tlnet_snapshot.verify_archives,
                ) as verify,
                redirect_stdout(io.StringIO()),
            ):
                rc = sync_tlnet_snapshot.main(
                    [
                        "--snapshot-id", "tl-2026.08",
                        "--local-tlnet", str(tlnet),
                        "--r2-bucket", "bucket",
                        "--manifest", str(manifest),
                        "--exclude-doc-src",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue(verify.call_args.kwargs["exclude_doc_src"])
            excludes = {
                call.kwargs["prefix"].rsplit("/", 1)[-1]: call.kwargs.get("exclude", ())
                for call in upload.call_args_list
            }
            self.assertEqual(excludes["archive"], sync_tlnet_snapshot.DOC_SRC_GLOBS)
            self.assertEqual(excludes["tlpkg"], ())

    def test_build_updated_manifest_preserves_previous_snapshot_in_registry(self) -> None:
        existing = json.loads(sync_tlnet_snapshot.DEFAULT_MANIFEST.read_text(encoding="utf-8"))
        updated = sync_tlnet_snapshot.build_updated_manifest(
            existing,
            snapshot_id="tl-2027.01",
            tinytex_version=None,
            repository_url="https://tmnet.alexmiller.phd/snapshots/tl-2027.01/tlnet",
            tlpdb_sha256="a" * 64,
            tlpdb_path=runtime.DEFAULT_TLPDB_PATH,
            asset_base_url="https://tmnet.alexmiller.phd/snapshots/tl-2027.01/tinytex",
        )
        self.assertEqual(updated["snapshot_id"], "tl-2027.01")
        self.assertIn("snapshots", updated)
        self.assertIn("tl-2026.08", updated["snapshots"])
        self.assertEqual(
            updated["snapshots"]["tl-2026.08"]["tlpdb_sha256"],
            existing["tlpdb_sha256"],
        )
        parsed = runtime._parse_runtime_manifest(updated)
        self.assertEqual(parsed.known_snapshots, ("tl-2027.01", "tl-2026.08"))


if __name__ == "__main__":
    unittest.main()
