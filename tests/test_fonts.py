from __future__ import annotations

import json
import tempfile
import unittest
from importlib.resources import files
from pathlib import Path

from texmini.fonts import scalable_font_candidates


class FontRecoveryTest(unittest.TestCase):
    def test_only_recorded_unmapped_managed_metrics_produce_candidates(self) -> None:
        cases = (
            ("eligible", "ecrm1000", False, False, "", True, ["sfrm1000.pfb"]),
            ("ts1", "tcrm1000", False, False, "", True, ["sfrm1000.pfb"]),
            ("cyrillic", "larm1000", False, False, "", True, ["sfrm1000.pfb"]),
            ("other-font", "unrelated1000", False, False, "", True, []),
            ("already-mapped", "ecrm1000", True, False, "", True, []),
            ("project-metric", "ecrm1000", False, True, "", True, []),
            ("map-line", "ecrm1000", False, False, r"\pdfmapline{}", True, []),
            ("map-file", "ecrm1000", False, False, r"\pdfmapfile{custom.map}", True, []),
            ("comment", "ecrm1000", False, False, "% \\pdfmapline{}", True, ["sfrm1000.pfb"]),
            ("different-error", "ecrm1000", False, False, "", False, []),
        )
        for label, metric, mapped, local, source_text, expansion_error, expected in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                root = project / "TinyTeX"
                root.mkdir()
                source = project / "paper.tex"
                source.write_text(source_text)
                log = project / "paper.log"
                log.write_text(
                    "pdfTeX error (font expansion): auto expansion is only possible with scalable fonts."
                    if expansion_error else "! Undefined control sequence."
                )
                font = (project if local else root) / f"{metric}.tfm"
                font.write_bytes(b"metric")
                font_map = root / "pdftex.map"
                font_map.write_text(f"{metric} ExistingFont <existing.pfb\n" if mapped else "% map\n")
                recorder = project / "paper.fls"
                recorder.write_text(f"PWD {project}\nINPUT {font}\nINPUT {font_map}\n")
                self.assertEqual(
                    scalable_font_candidates(root, log, recorder, [source]), expected,
                )

    def test_missing_evidence_and_external_maps_do_not_authorize_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            root = project / "TinyTeX"
            root.mkdir()
            log = project / "paper.log"
            recorder = project / "paper.fls"
            self.assertEqual(scalable_font_candidates(root, log, recorder, []), [])
            log.write_text("pdfTeX error (font expansion): auto expansion is only possible with scalable fonts.")
            self.assertEqual(scalable_font_candidates(root, log, recorder, []), [])
            font = root / "ecrm1000.tfm"
            font.write_bytes(b"metric")
            local_map = project / "custom.map"
            local_map.write_text("% custom map\n")
            for text in (
                f"PWD {project}\nINPUT {font}\n",
                f"INPUT {font}\nINPUT {local_map}\n",
                f"PWD {project}\nINPUT {font}\nINPUT {local_map}\n",
            ):
                recorder.write_text(text)
                self.assertEqual(scalable_font_candidates(root, log, recorder, []), [])

    def test_packaged_catalog_contains_exact_upstream_relationships(self) -> None:
        catalog = json.loads(files("texmini").joinpath("font_resources.json").read_text())
        self.assertEqual(catalog["outlines"]["ecrm1000"], "sfrm1000.pfb")
        self.assertEqual(catalog["outlines"]["ecrm1200"], "sfrm1200.pfb")
        self.assertNotIn("ecrm1234", catalog["outlines"])
        self.assertEqual(len(catalog["sources"]), 6)


if __name__ == "__main__":
    unittest.main()
