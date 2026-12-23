"""Offline tests for build receipts (`--receipt`, Milestone 4)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from texmini import build, cli, container, model, receipt  # noqa: E402
from texmini.model import BuildLayout, TexMiniError  # noqa: E402

REPOSITORY = "https://tmnet.alexmiller.phd/snapshots/tl-2026.08/tlnet"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_lock(**overrides) -> model.ProjectLock:
    values = dict(
        schema_version=1,
        texmini_version="0.7.0",
        snapshot_id="tl-2026.08",
        repository=REPOSITORY,
        tlpdb_sha256="f" * 64,
        tlpdb_path="tlpkg/texlive.tlpdb.xz",
        engine="pdflatex",
        shell_escape=False,
        packages=(model.LockedPackage("natbib", 79618), model.LockedPackage("latex", 1)),
    )
    values.update(overrides)
    return model.ProjectLock(**values)


class Project:
    """A synthetic project: <root>/.git, <root>/paper/paper.tex, <root>/generated/."""

    def __init__(self, base: Path, name: str = "work") -> None:
        self.root = base / name
        self.paper = self.root / "paper"
        self.runtime = base / f"{name}-runtime" / "view"
        (self.root / ".git").mkdir(parents=True)
        (self.root / "generated").mkdir()
        self.paper.mkdir()
        (self.runtime / "tex").mkdir(parents=True)
        (self.runtime / "tex" / "article.cls").write_text("runtime\n")
        self.files = {
            "paper/paper.tex": "\\documentclass{article}\\input{../generated/table.tex}\n",
            "paper/refs.bib": "@book{k, title={T}}\n",
            "generated/table.tex": "Slope & 0.434\n",
            "paper/paper.aux": "\\relax\n",
            "paper/paper.bbl": "\\begin{thebibliography}\n",
            "paper/paper.pdf": "%PDF-1.5 fake\n",
            "paper/paper.log": "log\n",
        }
        for relative, text in self.files.items():
            (self.root / relative).write_bytes(text.encode("utf-8"))  # LF on Windows too
        (self.paper / "texmini.lock").write_text("{}\n")
        self.write_records()

    def write_records(self, extra_inputs=(), extra_fdb=()) -> None:
        pwd = os.path.realpath(self.paper)
        lines = [
            f"PWD {pwd}",
            f"INPUT {self.runtime / 'tex' / 'article.cls'}",
            "INPUT paper.tex",
            "INPUT ./paper.aux",
            "INPUT paper.aux",
            "INPUT ../generated/table.tex",
            "INPUT ./paper.bbl",
            *(f"INPUT {name}" for name in extra_inputs),
            "OUTPUT paper.aux",
            "OUTPUT paper.log",
            "OUTPUT paper.pdf",
        ]
        (self.paper / "paper.fls").write_text("\n".join(lines) + "\n")
        fdb = [
            "# Fdb version 4",
            '["bibtex paper"] 1797934793.7 "paper.aux" "paper.bbl" "paper" 1797934793.9 0',
            '  "./refs.bib" 1797934779.9 86 f49f567e2c5e412a7f98ade3c04a30f3 ""',
            '  "paper.aux" 1797934793.8 707 f3b78c2b68b6a01b37a27318871bb5e3 "pdflatex"',
            "  (generated)",
            '  "paper.bbl"',
            '  "paper.blg"',
            '["pdflatex"] 1797934793.7 "paper.tex" "paper.pdf" "paper" 1797934793.9 0',
            '  "paper.bbl" 1797934793.7 369 c8e7ec7ee5b4c63e9b2cc1b17be9ac17 "bibtex paper"',
            '  "paper.tex" 1797934779.9 394 6fa37111e8b10374824d3dba372f2c92 ""',
            *extra_fdb,
            "  (generated)",
            '  "paper.aux"',
            '  "paper.pdf"',
        ]
        (self.paper / "paper.fdb_latexmk").write_text("\n".join(fdb) + "\n")

    def layout(self) -> BuildLayout:
        return BuildLayout(
            self.paper / "paper.tex", "paper", self.paper, self.paper,
            self.paper / "paper.pdf", self.paper / "paper.log",
        )

    def receipt(self, **overrides) -> receipt.Receipt:
        values = dict(
            layout=self.layout(),
            lock=make_lock(),
            lock_path=self.paper / "texmini.lock",
            latexmk_args=["paper.tex"],
            tex_file="paper.tex",
            engine="pdflatex",
            source_date_epoch="1767225600",
            platform="darwin",
            view_key="e" * 64,
            managed_roots=[self.runtime],
            texmini_version="0.7.0",
        )
        values.update(overrides)
        return receipt.build_receipt(**values)


class InputClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.project = Project(self.base)

    def test_project_inputs_exclude_generated_and_runtime_files(self) -> None:
        _base, inputs = receipt.collect_project_inputs(self.project.layout(), [self.project.runtime])
        self.assertEqual(
            sorted(inputs),
            ["../generated/table.tex", "paper.tex", "refs.bib"],
        )
        self.assertEqual(
            inputs["../generated/table.tex"], sha(b"Slope & 0.434\n")
        )

    def test_committed_bbl_without_a_bibtex_rule_is_a_project_input(self) -> None:
        fdb = self.project.paper / "paper.fdb_latexmk"
        fdb.write_text(
            "\n".join(
                line for line in fdb.read_text().splitlines()
                if "bibtex" not in line and "paper.bbl" not in line and "paper.blg" not in line
                and "refs.bib" not in line
            ) + "\n"
        )
        _base, inputs = receipt.collect_project_inputs(self.project.layout(), [self.project.runtime])
        self.assertIn("paper.bbl", inputs)
        self.assertNotIn("refs.bib", inputs)

    def test_symlink_into_the_runtime_is_excluded_and_project_symlink_hashed(self) -> None:
        (self.project.paper / "linked.cls").symlink_to(self.project.runtime / "tex" / "article.cls")
        (self.project.paper / "alias.tex").symlink_to(self.project.root / "generated" / "table.tex")
        self.project.write_records(extra_inputs=["linked.cls", "alias.tex"])
        _base, inputs = receipt.collect_project_inputs(self.project.layout(), [self.project.runtime])
        self.assertNotIn("linked.cls", inputs)
        self.assertEqual(inputs["alias.tex"], sha(b"Slope & 0.434\n"))

    def test_inputs_outside_the_project_boundary_are_rejected(self) -> None:
        outside = self.base / "elsewhere.tex"
        outside.write_text("x\n")
        self.project.write_records(extra_inputs=[os.fspath(outside)])
        with self.assertRaises(TexMiniError) as caught:
            receipt.collect_project_inputs(self.project.layout(), [self.project.runtime])
        self.assertIn("outside the project", str(caught.exception))
        self.assertIn("elsewhere.tex", str(caught.exception))

    def test_symlink_inside_the_project_to_a_file_outside_is_rejected(self) -> None:
        outside = self.base / "host-secret.tex"
        outside.write_text("secret\n")
        (self.project.paper / "data.tex").symlink_to(outside)
        self.project.write_records(extra_inputs=["data.tex"])
        with self.assertRaises(TexMiniError) as caught:
            receipt.collect_project_inputs(self.project.layout(), [self.project.runtime])
        self.assertIn("outside the project", str(caught.exception))
        self.assertIn("symlink to", str(caught.exception))

    def test_boundary_is_the_document_directory_without_git(self) -> None:
        (self.project.root / ".git").rmdir()
        with self.assertRaises(TexMiniError) as caught:
            receipt.collect_project_inputs(self.project.layout(), [self.project.runtime])
        self.assertIn("table.tex", str(caught.exception))
        self.assertEqual(receipt.project_boundary(self.project.paper), self.project.paper)

    def test_case_only_matches_are_rejected_on_case_insensitive_filesystems(self) -> None:
        probe = self.project.paper / "CaseProbe"
        probe.write_text("x")
        insensitive = (self.project.paper / "caseprobe").exists()
        probe.unlink()
        if not insensitive:
            self.skipTest("filesystem is case-sensitive")
        self.project.write_records(extra_inputs=["../generated/Table.tex"])
        with self.assertRaises(TexMiniError) as caught:
            receipt.collect_project_inputs(self.project.layout(), [self.project.runtime])
        self.assertIn("case-insensitively", str(caught.exception))
        self.assertIn("../generated/Table.tex (on disk: ../generated/table.tex)", str(caught.exception))

    def test_boundary_containment_uses_windows_path_semantics(self) -> None:
        # ntpath.commonpath matches case-insensitively but returns the first
        # argument's spelling, so an exact string compare rejected paths
        # inside the boundary that the build recorded with another case.
        import ntpath

        with patch.object(receipt.os, "path", ntpath):
            self.assertTrue(receipt._within(r"c:\Users\Me\paper\fig.tex", r"C:\Users\me\paper"))
            self.assertTrue(receipt._within("C:/Users/me/paper/a/b.tex", r"C:\Users\me\paper"))
            self.assertFalse(receipt._within(r"C:\Users\me\paper2\x.tex", r"C:\Users\me\paper"))
            self.assertFalse(receipt._within(r"C:\Users\me\x.tex", r"C:\Users\me\paper"))
            self.assertFalse(receipt._within(r"D:\Users\me\paper\x.tex", r"C:\Users\me\paper"))

    def test_latexmkrc_in_effect_is_hashed(self) -> None:
        rc = self.project.root / "latexmkrc"
        rc.write_bytes(b"$pdf_mode = 1;\n")
        self.assertEqual(receipt.latexmkrc_in_effect(self.project.root), rc)
        built = self.project.receipt(latexmkrc=rc)
        self.assertEqual(built.latexmkrc, "../latexmkrc")
        self.assertEqual(built.input_map["../latexmkrc"], sha(b"$pdf_mode = 1;\n"))

    def test_latexmkrc_configured_jobname_is_accepted_and_unsafe_rejected(self) -> None:
        rc = self.project.paper / "latexmkrc"
        rc.write_bytes(b"$jobname = 'manuscript';\n")
        data = json.loads(receipt.serialize_receipt(self.project.receipt(latexmkrc=rc)))
        parsed = receipt.parse_receipt({**data, "jobname": "manuscript"})
        self.assertEqual(parsed.jobname, "manuscript")
        with self.assertRaisesRegex(TexMiniError, "Invalid receipt"):
            receipt.parse_receipt({**data, "jobname": "../escape"})

    def test_xdv_bundled_fonts_are_recorded_as_project_inputs(self) -> None:
        from test_fonts import _build_minimal_xdv

        font_dir = self.project.paper / "fonts"
        font_dir.mkdir()
        bundled = font_dir / "CustomSerif-Regular.otf"
        bundled.write_bytes(b"OTTO-bundled")
        managed_font = self.project.runtime / "tex" / "lmroman.otf"
        managed_font.write_bytes(b"OTTO-managed")
        (self.project.paper / "paper.xdv").write_bytes(
            _build_minimal_xdv(["./fonts/CustomSerif-Regular.otf", os.fspath(managed_font)])
        )
        _base, inputs = receipt.collect_project_inputs(
            self.project.layout(), [self.project.runtime]
        )
        self.assertEqual(inputs["fonts/CustomSerif-Regular.otf"], sha(b"OTTO-bundled"))
        self.assertFalse(any("lmroman.otf" in key for key in inputs))

    def test_receipt_records_only_allowlisted_latexmk_arguments(self) -> None:
        hostile = [
            ["-e", "system('touch pwned')"],
            ["-r", "rc"],
            ["-norc"],
            ["-outdir=/tmp/out"],
            ["-outdir=build"],
            ["-auxdir=aux"],
            ["-output-directory=out"],
            ["-latexoption=-shell-escape"],
            ["-pdflatex=pdflatex -shell-escape %O %S"],
            ["-lualatex=lualatex %O %S"],
            ["-xelatex=xelatex %O %S"],
            ["-latex=latex %O %S"],
            ["-usepretex"],
            ["-pretex=\\write18{x}"],
            ["-shell-escape"],
            ["-pdflua"],
            ["-jobname=../up"],
            ["-jobname=/abs"],
            ["-jobname=a b"],
            ["-synctex=1"],
            ["--unknown"],
            ["-jobname=a", "-jobname=b"],
        ]
        for args in hostile:
            with self.subTest(args=args):
                with self.assertRaisesRegex(TexMiniError, "--receipt cannot record|at most one"):
                    receipt.recorded_latexmk_args([*args, "paper.tex"], "paper.tex")
                good = json.loads(receipt.serialize_receipt(
                    Project(Path(tempfile.mkdtemp(dir=self._tmp.name))).receipt()))
                with self.assertRaisesRegex(TexMiniError, "Invalid receipt"):
                    receipt.parse_receipt({**good, "latexmk_args": args})
        self.assertEqual(
            receipt.recorded_latexmk_args(["-jobname=pub-2026", "paper.tex"], "paper.tex"),
            ("-jobname=pub-2026",),
        )
        self.assertEqual(receipt.recorded_latexmk_args(["paper.tex"], "paper.tex"), ())


class SerializationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_receipts_are_canonical_and_identical_across_directories(self) -> None:
        first = Project(self.base, "alpha-project").receipt()
        second = Project(self.base, "some-other-name").receipt()
        text = receipt.serialize_receipt(first)
        self.assertEqual(text, receipt.serialize_receipt(second))
        self.assertTrue(text.endswith("}\n"))
        data = json.loads(text)
        self.assertEqual(list(data), sorted(data))
        self.assertEqual(text, json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
        for forbidden in (os.fspath(self.base), os.path.realpath(self.base), os.environ.get("USER", "\0"),
                          os.uname().nodename if hasattr(os, "uname") else "\0"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(data["pdf"], "paper.pdf")
        self.assertEqual(data["packages"], {"latex": 1, "natbib": 79618})
        self.assertIsNone(data["container"])

    def test_write_twice_is_byte_identical_and_round_trips(self) -> None:
        project = Project(self.base)
        target = project.paper / "paper.receipt.json"
        receipt.write_receipt(target, project.receipt())
        first = target.read_bytes()
        receipt.write_receipt(target, project.receipt())
        self.assertEqual(first, target.read_bytes())
        loaded = receipt.load_receipt(target)
        self.assertEqual(loaded, project.receipt())
        self.assertEqual(sorted(p.name for p in project.paper.iterdir() if p.name.endswith(".tmp")), [])

    def test_container_is_recorded(self) -> None:
        built = Project(self.base).receipt(container={"image": "r/i@sha256:" + "a" * 64, "platform": "linux/amd64"})
        data = json.loads(receipt.serialize_receipt(built))
        self.assertEqual(data["container"], {"image": "r/i@sha256:" + "a" * 64, "platform": "linux/amd64"})

    def test_parse_rejects_invalid_receipts(self) -> None:
        good = json.loads(receipt.serialize_receipt(Project(self.base).receipt()))
        receipt.parse_receipt(good)
        cases = [
            ("schema_version", 2),
            ("pdf", "/abs/paper.pdf"),
            ("pdf", "C:/paper.pdf"),
            ("document", "sub/paper.tex"),
            ("source_date_epoch", 1767225600),
            ("pdf_sha256", "x"),
            ("inputs", {"/etc/passwd": "a" * 64}),
            ("inputs", {"a\\b.tex": "a" * 64}),
            ("inputs", {}),
            ("container", {"image": "x"}),
            # A container receipt must record Linux (item: no container claim on macOS).
            ("container", {"image": "r/i@sha256:" + "a" * 64, "platform": "linux/arm64"}),
            ("container", {"image": "r/i@sha256:" + "a" * 64, "platform": "darwin/arm64"}),
            ("platform", "x86_64-linux"),
            ("engine", "tex"),
            ("jobname", "other"),
            ("host_leaks", ["leak"]),
            ("source_date_epoch", "1" * 13),
            ("source_date_epoch", "\u0661\u0662"),  # Arabic-Indic digits
            ("source_date_epoch", ""),
            ("inputs", {"a": "a" * 64, "a/b": "a" * 64}),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                with self.assertRaises(TexMiniError):
                    receipt.parse_receipt({**good, key: value})

    def test_default_receipt_path_follows_jobname(self) -> None:
        tex = self.base / "paper.tex"
        self.assertEqual(receipt.default_receipt_path(tex).name, "paper.receipt.json")
        self.assertEqual(
            cli.receipt_target("", os.fspath(tex), ["-jobname=pub", os.fspath(tex)]).name,
            "pub.receipt.json",
        )


class CliAndBuildWiringTests(unittest.TestCase):
    def test_receipt_requires_locked_and_reproducible(self) -> None:
        for argv in (
            ["--receipt", "paper.tex"],
            ["--locked", "--receipt", "paper.tex"],
            ["--reproducible", "--receipt", "paper.tex"],
            ["--lock", "--reproducible", "--receipt", "paper.tex"],
            ["--locked", "--reproducible", "--receipt=", "paper.tex"],
        ):
            with self.subTest(argv=argv), self.assertRaises(TexMiniError):
                cli.parse_args(argv)
        config = cli.parse_args(["--locked", "--reproducible", "--receipt", "paper.tex"])
        self.assertEqual((config.receipt, config.tex_file), ("", "paper.tex"))
        config = cli.parse_args(["--locked", "--reproducible", "--receipt=out/r.json", "paper.tex"])
        self.assertEqual(config.receipt, "out/r.json")
        self.assertNotIn("--receipt=out/r.json", config.latexmk_args)

    def test_explicit_epoch_overrides_environment_and_git(self) -> None:
        with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "5"}):
            env = build.apply_reproducible_env({}, Path("paper.tex"), "1767225600")
            self.assertEqual(env["SOURCE_DATE_EPOCH"], "1767225600")
            self.assertEqual(build.apply_reproducible_env({}, Path("paper.tex"))["SOURCE_DATE_EPOCH"], "5")

    def test_container_is_recorded_only_inside_a_texmini_container(self) -> None:
        image = "r/i@sha256:" + "a" * 64
        with patch.dict(os.environ, {container.IMAGE_ENV: image, container.PLATFORM_ENV: "linux/arm64",
                                     container.IN_CONTAINER_ENV: ""}):
            self.assertIsNone(build._receipt_container())
        with patch.dict(os.environ, {container.IMAGE_ENV: image, container.PLATFORM_ENV: "linux/arm64",
                                     container.IN_CONTAINER_ENV: "1"}):
            # The environment alone is not enough evidence (e.g. exported on macOS).
            with patch.object(container, "in_texmini_image", return_value=False):
                self.assertIsNone(build._receipt_container())
            with patch.object(container, "in_texmini_image", return_value=True):
                self.assertEqual(
                    build._receipt_container(), {"image": image, "platform": "linux/arm64"}
                )

    def test_in_texmini_image_requires_linux_marker_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "container-image"
            env = {container.IN_CONTAINER_ENV: "1"}
            self.assertFalse(container.in_texmini_image(env, system="Linux", marker=marker))
            marker.write_text("x")
            os.chmod(marker, 0o444)
            owned_by_root = os.stat(marker).st_uid == 0
            self.assertEqual(
                container.in_texmini_image(env, system="Linux", marker=marker), owned_by_root
            )
            self.assertFalse(container.in_texmini_image(env, system="Darwin", marker=marker))
            self.assertFalse(container.in_texmini_image({}, system="Linux", marker=marker))
            root_owned = os.stat_result((0o100444, 0, 0, 1, 0, 0, 1, 0, 0, 0))
            with patch.object(Path, "lstat", return_value=root_owned):
                self.assertTrue(container.in_texmini_image(env, system="Linux", marker=marker))
                self.assertFalse(container.in_texmini_image(env, system="Darwin", marker=marker))
            writable = os.stat_result((0o100666, 0, 0, 1, 0, 0, 1, 0, 0, 0))
            with patch.object(Path, "lstat", return_value=writable):
                self.assertFalse(container.in_texmini_image(env, system="Linux", marker=marker))

    def test_epoch_validation_accepts_only_ascii_digits(self) -> None:
        for value in ("\u0661\u0662\u0663", "1" * 13, "-1", "1e9"):
            with self.subTest(value=value):
                with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": value}), \
                        self.assertRaises(TexMiniError):
                    build.resolve_source_date_epoch(Path("paper.tex"))
                for reproducible in (True, False):
                    with tempfile.TemporaryDirectory() as directory, \
                            self.assertRaises(TexMiniError):
                        (Path(directory) / "paper.tex").write_text("x")
                        container.plan_container_run(
                            ["--container", "paper.tex"], tex_file="paper.tex",
                            image=container.parse_image_ref("r/i@sha256:" + "a" * 64),
                            platform="linux/amd64", reproducible=reproducible, offline=False,
                            bundle=None, cwd=Path(directory),
                            environ={"SOURCE_DATE_EPOCH": value},
                            source_date_epoch=lambda _s: value, run_git=lambda _d: None,
                        )
        with patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1767225600"}):
            self.assertEqual(build.resolve_source_date_epoch(Path("paper.tex")), "1767225600")

    def test_container_build_forwards_receipt_and_epoch(self) -> None:
        image = "ghcr.io/alexmill/texmini@sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as directory:
            paper = Path(directory)
            (paper / "paper.tex").write_text("x")
            plan = container.plan_container_run(
                ["--container", "--locked", "--reproducible", "--receipt", "paper.tex"],
                tex_file="paper.tex",
                image=container.parse_image_ref(image),
                platform="linux/amd64",
                reproducible=True,
                offline=False,
                bundle=None,
                cwd=paper,
                environ={},
                source_date_epoch=lambda _source: "1767225600",
                run_git=lambda _directory: None,
            )
        self.assertEqual(plan.texmini_args, ("--locked", "--reproducible", "--receipt", "paper.tex"))
        env = dict(plan.env)
        self.assertEqual(env["SOURCE_DATE_EPOCH"], "1767225600")
        self.assertEqual(env[container.IMAGE_ENV], image)
        self.assertEqual(env[container.PLATFORM_ENV], "linux/amd64")

    def test_cli_container_receipt_forwards_flags_and_epoch(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from texmini import lockfile

        image = "ghcr.io/alexmill/texmini@sha256:" + "a" * 64
        launched = []
        with tempfile.TemporaryDirectory() as directory:
            paper = Path(directory)
            (paper / "paper.tex").write_text("\\documentclass{article}\\begin{document}x\\end{document}\n")
            lockfile.write_lockfile(
                paper / "texmini.lock",
                make_lock(container_image=image, container_platform="linux/amd64"),
            )
            previous = Path.cwd()
            os.chdir(paper)
            try:
                with patch.object(container, "detect_container_engine",
                                  return_value=container.ContainerEngine("docker", "docker", False)), \
                        patch.object(container, "run_container",
                                     side_effect=lambda argv, reporter: launched.append(argv) or 0), \
                        patch.object(container, "_git_toplevel", lambda _d: None), \
                        patch.object(container, "selinux_enforcing", return_value=False), \
                        patch.object(container, "host_user_ids", return_value=(501, 20)), \
                        patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1767225600",
                                                "TEXMINI_IN_CONTAINER": ""}), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    code = cli.main(["--container", "--locked", "--reproducible", "--receipt", "paper.tex"])
            finally:
                os.chdir(previous)
        self.assertEqual(code, 0)
        argv = launched[0]
        self.assertEqual(argv[argv.index(image) + 1:], ["--locked", "--reproducible", "--receipt", "paper.tex"])
        self.assertIn("SOURCE_DATE_EPOCH=1767225600", argv)
        self.assertIn(f"{container.IMAGE_ENV}={image}", argv)


if __name__ == "__main__":
    unittest.main()
