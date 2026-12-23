from __future__ import annotations

import io
import os
import random
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from texmini import model, project, reporting, runtime


class ProjectTest(unittest.TestCase):
    def test_fast_comment_stripper_matches_character_scan_reference(self) -> None:
        def reference(source: str) -> str:
            uncommented: list[str] = []
            for line in source.splitlines(keepends=True):
                for index, character in enumerate(line):
                    if character != "%":
                        continue
                    preceding_backslashes = 0
                    cursor = index - 1
                    while cursor >= 0 and line[cursor] == "\\":
                        preceding_backslashes += 1
                        cursor -= 1
                    if preceding_backslashes % 2:
                        continue
                    ending = (
                        "\r\n"
                        if line.endswith("\r\n")
                        else "\n"
                        if line.endswith("\n")
                        else ""
                    )
                    line = f"{line[:index]}{ending}"
                    break
                uncommented.append(line)
            return "".join(uncommented)

        rng = random.Random(20260816)
        examples = [
            "plain text",
            "escaped \\% text % comment\n",
            "even \\\\% comment\r\nnext",
            "odd \\\\\\% literal\r\nlast % no newline",
        ]
        examples.extend(
            "".join(rng.choice("abc XYZ%\\\n\r") for _ in range(rng.randrange(300)))
            for _ in range(500)
        )

        for source in examples:
            self.assertEqual(project.strip_tex_comments(source), reference(source))

    def test_detect_tex_file_auto_detects_single_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("paper.tex").write_text("source", encoding="utf-8")
                args: list[str] = []
                detected = project.detect_tex_file(args, None)
            finally:
                os.chdir(previous)

        self.assertEqual(detected, "paper.tex")
        self.assertEqual(args, ["paper.tex"])

    def test_detect_tex_file_rejects_missing_explicit_source(self) -> None:
        with self.assertRaisesRegex(model.TexMiniError, "missing.tex.*does not exist"):
            project.detect_tex_file(["missing.tex"], "missing.tex")

    def test_detect_tex_file_selects_unique_main_document(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            previous = Path.cwd()
            try:
                os.chdir(directory)
                Path("chapter.tex").write_text("Chapter", encoding="utf-8")
                Path("draft.tex").write_text(
                    "% \\documentclass{book}\n", encoding="utf-8"
                )
                Path("main.tex").write_text("\\documentclass{book}\n", encoding="utf-8")
                args: list[str] = []
                detected = project.detect_tex_file(args, None)
            finally:
                os.chdir(previous)

        self.assertEqual(detected, "main.tex")

    def test_engine_directive_and_explicit_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text(
                "% !TeX program = xelatex\n\\documentclass{article}\n", encoding="utf-8"
            )

            self.assertEqual(
                project.resolve_engine(None, str(source), reporting.Reporter()),
                "xelatex",
            )
            self.assertEqual(
                project.resolve_engine("lualatex", str(source), reporting.Reporter()),
                "lualatex",
            )

    def test_unsupported_engine_directive_warns_and_uses_pdflatex(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text("% !TEX TS-program = context\n", encoding="utf-8")
            errors = io.StringIO()
            with redirect_stderr(errors):
                engine = project.resolve_engine(None, str(source), reporting.Reporter())

        self.assertEqual(engine, "pdflatex")
        self.assertIn("unsupported TeX program 'context'", errors.getvalue())

    def test_explicit_missing_bibliography_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text("\\bibliography{missing}\n", encoding="utf-8")
            with self.assertRaisesRegex(model.TexMiniError, "not found"):
                project.check_bibliography(
                    str(source), [str(Path(directory) / "missing.bib")]
                )

    def test_source_cache_refreshes_after_change(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text("first", encoding="utf-8")
            self.assertEqual(project.read_source_file(str(source)), "first")
            source.write_text("second version", encoding="utf-8")
            self.assertEqual(project.read_source_file(str(source)), "second version")

    def test_source_requirements_extract_classes_packages_and_biber(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text(
                "\\documentclass{memoir}\n\\usepackage{geometry,microtype}\n"
                "\\usepackage[backend=biber]{biblatex}\n\\bibliographystyle{plainnat}\n",
                encoding="utf-8",
            )
            files, packages = runtime.tex_source_requirements(str(source))

        self.assertEqual(
            files,
            [
                "memoir.cls",
                "geometry.sty",
                "microtype.sty",
                "biblatex.sty",
                "plainnat.bst",
            ],
        )
        self.assertEqual(packages, ["biber"])

    def test_source_requirements_preserve_project_subdirectory_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text(
                "\\documentclass{classes/publisher}\n"
                "\\usepackage{styles/local}\n"
                "\\bibliographystyle{bibliography/custom}\n",
                encoding="utf-8",
            )

            requirements = project.analyze_source_requirements(str(source))

        self.assertEqual(
            requirements.files,
            (
                "classes/publisher.cls",
                "styles/local.sty",
                "bibliography/custom.bst",
            ),
        )

    def test_source_requirements_ignore_commented_directives(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text(
                "\\documentclass{article}\n"
                "% \\usepackage{minted}\n"
                "\\usepackage{geometry}% \\usepackage{microtype}\n"
                "Escaped percent: \\%\n",
                encoding="utf-8",
            )
            files, packages = runtime.tex_source_requirements(str(source))

        self.assertEqual(files, ["article.cls", "geometry.sty"])
        self.assertEqual(packages, [])
        self.assertFalse(
            project.source_uses_bibliography("% \\addbibresource{refs.bib}\n")
        )

    def test_source_requirements_follow_local_inputs_and_detect_tools(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "main.tex").write_text(
                "\\documentclass{article}\n\\input{chapter}\n\\bibliography{refs}\n",
                encoding="utf-8",
            )
            (root / "chapter.tex").write_text(
                "\\usepackage[xindy]{glossaries}\n\\makeglossaries\n"
                "\\usepackage{imakeidx,minted}\n\\makeindex\n",
                encoding="utf-8",
            )

            requirements = project.analyze_source_requirements(str(root / "main.tex"))

        self.assertIn("glossaries.sty", requirements.files)
        self.assertIn("imakeidx.sty", requirements.files)
        self.assertEqual(
            requirements.tools, ("bibtex", "makeglossaries", "xindy", "makeindex")
        )
        self.assertTrue(requirements.uses_minted)
        self.assertEqual(
            {path.name for path in requirements.sources}, {"main.tex", "chapter.tex"}
        )

    def test_source_requirements_follow_unique_nested_project_style(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "paper.tex"
            source.write_text("\\usepackage{local}\n", encoding="utf-8")
            style = root / "vendor" / "local.sty"
            style.parent.mkdir()
            style.write_text("\\RequirePackage{transitive}\n", encoding="utf-8")

            requirements = project.analyze_source_requirements(str(source))

        self.assertIn("local.sty", requirements.files)
        self.assertIn("transitive.sty", requirements.files)
        self.assertIn(style.resolve(), requirements.sources)

    def test_source_requirements_follow_local_biblatex_style_pair(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "paper.tex"
            source.write_text("\\usepackage{local}\n", encoding="utf-8")
            style = root / "vendor" / "local.sty"
            style.parent.mkdir()
            style.write_text(
                "\\RequirePackage[style=custom]{biblatex}\n", encoding="utf-8"
            )
            bbx = root / "vendor" / "custom.bbx"
            cbx = root / "vendor" / "custom.cbx"
            bbx.write_text("\\RequirePackage{from-bbx}\n", encoding="utf-8")
            cbx.write_text("\\RequirePackage{from-cbx}\n", encoding="utf-8")

            requirements = project.analyze_source_requirements(str(source))

        self.assertIn("custom.bbx", requirements.files)
        self.assertIn("custom.cbx", requirements.files)
        self.assertIn("from-bbx.sty", requirements.files)
        self.assertIn("from-cbx.sty", requirements.files)
        self.assertIn("biber", requirements.tools)
        self.assertIn(style.resolve(), requirements.sources)
        self.assertIn(bbx.resolve(), requirements.sources)
        self.assertIn(cbx.resolve(), requirements.sources)

    def test_source_requirements_distinguish_biblatex_style_options(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text(
                "\\usepackage[bibstyle=references,citestyle=citations]{biblatex}\n",
                encoding="utf-8",
            )

            requirements = project.analyze_source_requirements(str(source))

        self.assertIn("references.bbx", requirements.files)
        self.assertIn("citations.cbx", requirements.files)
        self.assertNotIn("references.cbx", requirements.files)
        self.assertNotIn("citations.bbx", requirements.files)

    def test_source_requirements_do_not_guess_ambiguous_biblatex_style(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "paper.tex"
            source.write_text(
                "\\usepackage[bibstyle=custom]{biblatex}\n", encoding="utf-8"
            )
            first = root / "one" / "custom.bbx"
            second = root / "two" / "custom.bbx"
            first.parent.mkdir()
            second.parent.mkdir()
            first.write_text("\\RequirePackage{first-only}\n", encoding="utf-8")
            second.write_text("\\RequirePackage{second-only}\n", encoding="utf-8")

            requirements = project.analyze_source_requirements(str(source))

        self.assertNotIn("first-only.sty", requirements.files)
        self.assertNotIn("second-only.sty", requirements.files)
        self.assertIn(first.resolve(), requirements.sources)
        self.assertIn(second.resolve(), requirements.sources)

    def test_source_requirements_do_not_guess_between_duplicate_nested_styles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "paper.tex"
            source.write_text("\\usepackage{local}\n", encoding="utf-8")
            first = root / "one" / "local.sty"
            second = root / "two" / "local.sty"
            first.parent.mkdir()
            second.parent.mkdir()
            first.write_text("\\RequirePackage{first-only}\n", encoding="utf-8")
            second.write_text("\\RequirePackage{second-only}\n", encoding="utf-8")

            requirements = project.analyze_source_requirements(str(source))

        self.assertEqual(requirements.files, ("local.sty",))
        self.assertNotIn("first-only.sty", requirements.files)
        self.assertNotIn("second-only.sty", requirements.files)
        self.assertIn(first.resolve(), requirements.sources)
        self.assertIn(second.resolve(), requirements.sources)

    def test_source_requirements_record_unique_nested_bibliography_style(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "paper.tex"
            source.write_text(
                "\\bibliographystyle{custom}\n", encoding="utf-8"
            )
            style = root / "bibliography" / "custom.bst"
            style.parent.mkdir()
            style.write_text("ENTRY {} {} {}\n", encoding="utf-8")

            requirements = project.analyze_source_requirements(str(source))

        self.assertIn("custom.bst", requirements.files)
        self.assertIn(style.resolve(), requirements.sources)

    def test_source_requirements_detect_eps_converter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "figure.eps").write_text("eps", encoding="utf-8")
            source = root / "paper.tex"
            source.write_text(
                "\\includegraphics{figure}\\includegraphics{other.eps}\n",
                encoding="utf-8",
            )

            requirements = project.analyze_source_requirements(str(source))

        self.assertIn("repstopdf", requirements.tools)

    def test_missing_referenced_bibliography_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text(
                "\\bibliography{references-not-present}\n", encoding="utf-8"
            )
            errors = io.StringIO()
            with redirect_stderr(errors):
                project.check_bibliography(str(source), [])

        self.assertIn("references-not-present.bib", errors.getvalue())
        self.assertNotIn("Multiple bibliography files found", errors.getvalue())

    def test_explicit_bibliography_path_satisfies_source_reference(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_directory = root / "paper"
            source_directory.mkdir()
            source = source_directory / "paper.tex"
            source.write_text("\\bibliography{refs}\n", encoding="utf-8")
            bibliography = root / "refs.bib"
            bibliography.write_text("@book{x}\n", encoding="utf-8")
            errors = io.StringIO()
            with redirect_stderr(errors):
                project.check_bibliography(str(source), [str(bibliography)])

        self.assertEqual(errors.getvalue(), "")

    def test_bibliography_discovery_uses_source_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source_directory = Path(directory) / "docs"
            source_directory.mkdir()
            source = source_directory / "paper.tex"
            source.write_text("\\addbibresource{refs.bib}\n", encoding="utf-8")
            (source_directory / "refs.bib").write_text("@book{x}\n", encoding="utf-8")
            errors = io.StringIO()
            with redirect_stderr(errors):
                project.check_bibliography(str(source), [])

        self.assertEqual(errors.getvalue(), "")

    def test_unreferenced_bibliography_warning_does_not_suggest_source_edit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "paper.tex"
            source.write_text("\\usepackage{biblatex}\n", encoding="utf-8")
            bibliography = Path(directory) / "references.bib"
            bibliography.write_text("@book{x}\n", encoding="utf-8")
            errors = io.StringIO()
            with redirect_stderr(errors):
                project.check_bibliography(str(source), [])

        self.assertIn("is not referenced", errors.getvalue())
        self.assertNotIn("addbibresource", errors.getvalue())
        self.assertNotIn("may need", errors.getvalue())

    def test_log_requirements_extract_missing_file_font_and_biber(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "paper.log"
            log.write_text(
                "! LaTeX Error: File `geometry.sty' not found.\n"
                "mktextfm tcrm1000\n"
                "Package biblatex Warning: Please (re)run Biber on the file:\n",
                encoding="utf-8",
            )
            files, packages = project.tex_log_requirements(log)

        self.assertEqual(files, ["geometry.sty", "tcrm1000.tfm"])
        self.assertEqual(packages, ["biber"])

    def test_log_requirements_extract_encoding_without_guessing_font_package(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "paper.log"
            log.write_text(
                "pdfTeX error: pdflatex (file 8r.enc): cannot open encoding file for reading\n"
                "pdfTeX error (font expansion): auto expansion is only possible with scalable fonts\n",
                encoding="utf-8",
            )

            files, packages = project.tex_log_requirements(log)

        self.assertEqual(files, ["8r.enc"])
        self.assertEqual(packages, [])

    def test_log_requirements_ignore_optional_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "paper.log"
            log.write_text(
                "Package biblatex Info: ... file 'biblatex-dm.cfg' not found.\n"
                "File 'optional.cfg' not found, skipping.\n",
                encoding="utf-8",
            )

            files, packages = project.tex_log_requirements(log)

        self.assertEqual(files, [])
        self.assertEqual(packages, [])

    def test_log_requirements_tolerate_disappearing_or_unreadable_log(self) -> None:
        log = Path("paper.log")
        for error in (FileNotFoundError("gone"), PermissionError("unreadable")):
            with (
                self.subTest(error=type(error).__name__),
                patch("pathlib.Path.read_text", side_effect=error),
            ):
                self.assertEqual(project.tex_log_requirements(log), ([], []))


    def test_log_requirements_only_recover_named_runtime_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "paper.log"
            log.write_text(
                "No file paper.aux.\nNo file paper.toc.\nNo file chapter.tex.\n"
                "No file optional.cfg.\nNo file ./local.fd.\n"
                "No file LGRcmr.fd.\n"
                "Package babel Error: Unknown option 'english'.\n"
                "language definition file `english.ldf' was not found.\n",
                encoding="utf-8",
            )
            self.assertEqual(project.tex_log_requirements(log), (["lgrcmr.fd", "english.ldf"], []))

    def test_unknown_babel_option_does_not_imply_missing_language_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "paper.log"
            log.write_text("Package babel Error: Unknown option 'english'.\n", encoding="utf-8")
            self.assertEqual(project.tex_log_requirements(log), ([], []))

    def test_implicit_language_resources_require_babel_runtime_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "paper.log"
            log.write_text(
                "Package babel Error: Unknown option 'english'.\n"
                "Package babel Error: Unknown option 'polutonikogreek'.\n"
                "Package babel Error:\nUnknown option `english'.\n"
                "Package other Error: Unknown option 'french'.\n"
                "Package babel Warning: Unknown option 'german'.\n"
                "Package babel Error: Unknown option '../local'.\n",
                encoding="utf-8",
            )
            self.assertEqual(project.babel_language_candidates(log),
                             ["english.ldf", "polutonikogreek.ldf"])

    def test_utf8_encoding_candidates_requires_unicode_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "paper.log"
            log.write_text(
                "Now handling font encoding LGR ...\n"
                "... no UTF-8 mapping file for font encoding LGR\n",
                encoding="utf-8",
            )
            self.assertEqual(project.utf8_encoding_candidates(log), [])
            log.write_text(
                "Now handling font encoding LGR ...\n"
                "... no UTF-8 mapping file for font encoding LGR\n"
                "LaTeX Error: Unicode character Η (U+0397) not set up for use with LaTeX.\n",
                encoding="utf-8",
            )
            self.assertEqual(project.utf8_encoding_candidates(log), ["lgrenc.dfu"])



if __name__ == "__main__":
    unittest.main()
