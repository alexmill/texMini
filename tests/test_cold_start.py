from __future__ import annotations

import hashlib
import lzma
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from texmini import model, runtime, view


class InMemoryTlpdbResolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        runtime.clear_verified_tlpdb_cache()

    def tearDown(self) -> None:
        runtime.clear_verified_tlpdb_cache()

    def test_pinned_snapshot_resolves_in_memory_without_tlmgr_search(self) -> None:
        tlpdb_text = (
            "name 00texlive.config\n"
            "category TLCore\n"
            "revision 70000\n\n"
            "name fancyhdr\n"
            "category Package\n"
            "revision 65000\n"
            "relocated 1\n"
            "runfiles size=2\n"
            " RELOC/tex/latex/fancyhdr/fancyhdr.sty\n\n"
            "name pdftex\n"
            "category TLCore\n"
            "revision 70001\n"
            "runfiles size=1\n"
            " texmf-dist/doc/pdftex/tests/fancyhdr.sty\n\n"
            "name pkg-a\n"
            "category Package\n"
            "revision 100\n"
            "runfiles size=1\n"
            " texmf-dist/tex/latex/pkg-a/ambig.sty\n"
            " texmf-dist/tex/latex/pkg-a/nested/unique.sty\n\n"
            "name pkg-b\n"
            "category Package\n"
            "revision 101\n"
            "runfiles size=1\n"
            " texmf-dist/tex/latex/pkg-b/ambig.sty\n"
            " texmf-dist/source/latex/pkg-b/fancyhdr.sty\n"
        )
        compressed = lzma.compress(tlpdb_text.encode("utf-8"))
        tlpdb_sha256 = hashlib.sha256(compressed).hexdigest()

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory) / "state"
            root = state_dir / "TinyTeX"
            root.mkdir(parents=True)
            cache_file = state_dir / "tlpdb" / f"{tlpdb_sha256}-texlive.tlpdb.xz"
            cache_file.parent.mkdir(parents=True)
            cache_file.write_bytes(compressed)
            package_map_file = state_dir / "package-map.json"

            with (
                patch("texmini.runtime.verify_repository_tlpdb", return_value=True),
                patch("texmini.runtime.run_command") as run_cmd,
            ):
                resolved = runtime.resolve_tinytex_packages(
                    root,
                    ["fancyhdr.sty", "nested/unique.sty", "ambig.sty", "unknown.sty"],
                    cache_path=package_map_file,
                    env={},
                    repository="https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet",
                    tlpdb_sha256=tlpdb_sha256,
                    tlpdb_path="tlpkg/texlive.tlpdb.xz",
                )

            run_cmd.assert_not_called()
            self.assertEqual(
                resolved,
                {
                    "fancyhdr.sty": "fancyhdr",
                    "nested/unique.sty": "pkg-a",
                },
            )


class ParallelFetchHelperTest(unittest.TestCase):
    def test_download_concurrency_env_validation_and_bounds(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(view.download_concurrency(), view.DEFAULT_DOWNLOAD_CONCURRENCY)
        with patch.dict(os.environ, {"TEXMINI_DOWNLOAD_CONCURRENCY": "4"}, clear=True):
            self.assertEqual(view.download_concurrency(), 4)
        with patch.dict(os.environ, {"TEXMINI_DOWNLOAD_CONCURRENCY": "999"}, clear=True):
            self.assertEqual(view.download_concurrency(), view.MAX_DOWNLOAD_CONCURRENCY)
        for bad in ("0", "-2", "fast"):
            with (
                patch.dict(os.environ, {"TEXMINI_DOWNLOAD_CONCURRENCY": bad}, clear=True),
                self.assertRaisesRegex(model.TexMiniError, "TEXMINI_DOWNLOAD_CONCURRENCY"),
            ):
                view.download_concurrency()

    def test_fetch_in_parallel_runs_concurrently_and_preserves_order(self) -> None:
        lock = threading.Lock()
        active = 0
        peak = 0
        barrier = threading.Barrier(3, timeout=5)

        def worker(item: int) -> int:
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            if item < 3:
                barrier.wait()
            time.sleep(0.01 * (4 - item))
            with lock:
                active -= 1
            return item * 10

        results = view.fetch_in_parallel([0, 1, 2, 3], worker, max_workers=3)
        self.assertEqual(results, [0, 10, 20, 30])
        self.assertGreaterEqual(peak, 3)

    def test_fetch_in_parallel_propagates_worker_errors(self) -> None:
        def worker(item: int) -> int:
            if item == 2:
                raise model.TexMiniError("Error: checksum mismatch")
            return item

        with self.assertRaisesRegex(model.TexMiniError, "checksum mismatch"):
            view.fetch_in_parallel([0, 1, 2, 3], worker, max_workers=3)


if __name__ == "__main__":
    unittest.main()
