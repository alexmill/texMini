from __future__ import annotations

import json
import struct
import tempfile
import unittest
from importlib.resources import files
from pathlib import Path

from texmini.fonts import (
    detect_system_font_leaks,
    scalable_font_candidates,
    xdv_native_font_paths,
)


def _build_minimal_xdv(font_paths: list[str], *, flags: int = 0) -> bytes:
    """Build a minimal valid XDV v7 file whose postamble defines ``font_paths``."""
    preamble = b"\xf7\x07" + struct.pack(">III", 25400000, 473628672, 1000) + b"\x00"
    post_ptr = len(preamble)
    post = b"\xf8" + struct.pack(">IIIIIIHH", 0xFFFFFFFF, 25400000, 473628672, 1000, 0, 0, 1, 1)
    defs = bytearray()
    for fontnum, font_path in enumerate(font_paths, start=1):
        encoded = font_path.encode("utf-8")
        defs.append(252)  # XDV_DEFINE_NATIVE_FONT
        defs.extend(struct.pack(">IIH", fontnum, 655360, flags))
        defs.append(len(encoded))
        defs.extend(encoded)
        defs.extend(struct.pack(">I", 0))  # font index
        if flags & 0x0200:
            defs.extend(struct.pack(">I", 0x000000FF))
        if flags & 0x1000:
            defs.extend(struct.pack(">I", 65536))
    post_post = b"\xf9" + struct.pack(">I", post_ptr) + b"\x07" + b"\xdf\xdf\xdf\xdf"
    return preamble + post + bytes(defs) + post_post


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

    def test_xdv_native_font_paths_and_host_leak_detection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            runtime_root = base / "TinyTeX"
            project_root = base / "project"
            host_root = base / "SystemFonts"
            (runtime_root / "fonts").mkdir(parents=True)
            (project_root / "fonts").mkdir(parents=True)
            host_root.mkdir(parents=True)

            managed_font = runtime_root / "fonts" / "lmmono10-regular.otf"
            bundled_font = project_root / "fonts" / "CustomSerif-Regular.otf"
            host_font = host_root / "Courier New.ttf"
            for font in (managed_font, bundled_font, host_font):
                font.write_bytes(b"OTTO")

            xdv_clean = project_root / "clean.xdv"
            xdv_clean.write_bytes(
                _build_minimal_xdv(
                    [str(managed_font), "./fonts/CustomSerif-Regular.otf"],
                    flags=0x0200,
                )
            )
            self.assertEqual(
                xdv_native_font_paths(xdv_clean),
                [str(managed_font), "./fonts/CustomSerif-Regular.otf"],
            )
            fls_clean = project_root / "clean.fls"
            fls_clean.write_text(f"PWD {project_root}\nINPUT clean.tex\n", encoding="utf-8")
            log_clean = project_root / "clean.log"
            log_clean.write_text("clean log\n", encoding="utf-8")
            self.assertEqual(
                detect_system_font_leaks(
                    runtime_root, fls_clean, log_clean, project_root=project_root
                ),
                [],
            )

            xdv_leak = project_root / "leak.xdv"
            xdv_leak.write_bytes(_build_minimal_xdv([str(host_font)]))
            fls_leak = project_root / "leak.fls"
            fls_leak.write_text(f"PWD {project_root}\nINPUT leak.tex\n", encoding="utf-8")
            log_leak = project_root / "leak.log"
            log_leak.write_text("wrapped log without single-line font path\n", encoding="utf-8")
            self.assertEqual(
                detect_system_font_leaks(
                    runtime_root, fls_leak, log_leak, project_root=project_root
                ),
                [str(host_font.resolve())],
            )


if __name__ == "__main__":
    unittest.main()
