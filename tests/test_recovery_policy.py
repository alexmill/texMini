from dataclasses import replace
from itertools import product, permutations
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from texmini.recovery import DependencyEvidence, RecoveryPlan, authorize_recovery
from texmini import build, runtime
from texmini.reporting import Reporter


class RecoveryPolicyTest(unittest.TestCase):
    def test_same_boundary_across_subsystems(self) -> None:
        resources = (
            ("geometry.sty", "file", "geometry", "texlive-file-index"),
            ("english.ldf", "file", "babel-english", "texlive-file-index"),
            ("lgrcmr.fd", "file", "cbfonts-fd", "texlive-file-index"),
            ("sfrm1000.pfb", "file", "cm-super", "texlive-file-index"),
            ("nature.bbx", "file", "biblatex-nature", "texlive-file-index"),
            ("biber", "tool", "biber", "supported-tool"),
            ("makeindex", "tool", "makeindex", "supported-tool"),
            ("xelatex", "tool", "xetex", "supported-tool"),
        )
        for name, kind, provider, basis in resources:
            for required, absent, owned, unique, enabled, fresh in product((False, True), repeat=6):
                with self.subTest(resource=name, state=(required, absent, owned, unique, enabled, fresh)):
                    item = DependencyEvidence(
                        name, kind, "observed request" if required else "",
                        "lookup" if absent else None, "managed" if owned else "project",
                        (provider,) if unique else (provider, "alternative"), basis,
                    )
                    plan = authorize_recovery(
                        [item], auto_install=enabled, attempted=() if fresh else (provider,),
                    )
                    self.assertEqual(plan.packages, (provider,) if all((required, absent, owned, unique, enabled, fresh)) else ())

    def test_conflicting_evidence_cannot_be_overridden_by_order(self) -> None:
        valid = DependencyEvidence("english.ldf", "file", "Babel", "lookup", "managed", ("babel-english",), "texlive-file-index")
        for conflicting in (
            replace(valid, ownership="unknown"), replace(valid, ownership="project"),
            replace(valid, absence=None), replace(valid, providers=("another-provider",)),
        ):
            for items in permutations([valid, conflicting]):
                self.assertEqual(authorize_recovery(items, auto_install=True).packages, ())

    def test_local_paths_content_and_unsupported_tools_are_never_install_plans(self) -> None:
        valid = DependencyEvidence("geometry.sty", "file", "diagnostic", "diagnostic", "managed", ("geometry",), "texlive-file-index")
        for name in ("./geometry.sty", "../geometry.sty", "nested/../geometry.sty", "/geometry.sty", r"C:\geometry.sty", "chapter.tex", "refs.bib", "figure.pdf"):
            with self.subTest(resource=name):
                self.assertEqual(authorize_recovery([replace(valid, resource=name)], auto_install=True).packages, ())
        for item in (
            replace(valid, provider_basis="guess"), replace(valid, providers=()),
            replace(valid, providers=("",)), replace(valid, kind="edit-source"),
            replace(valid, resource="gs", kind="tool", providers=("ghostscript",), provider_basis="supported-tool"),
            replace(valid, resource="biber", kind="tool", providers=("xetex",), provider_basis="supported-tool"),
        ):
            self.assertEqual(authorize_recovery([item], auto_install=True).packages, ())

    def test_transitive_paths_require_diagnostic_and_exact_provider_evidence(self) -> None:
        item = DependencyEvidence("nested/module.sty", "file", "TeX diagnostic", "diagnostic", "managed", ("module",), "texlive-file-index")
        self.assertEqual(authorize_recovery([item], auto_install=True).packages, ("module",))
        self.assertEqual(authorize_recovery([replace(item, absence="lookup")], auto_install=True).packages, ())

    def test_rerun_request_does_not_authorize_installing_an_available_tool(self) -> None:
        with patch("texmini.build.managed_executable", return_value=Path("/managed/biber")):
            plan = build._dependency_plan(
                Path("/managed"), {}, {}, set(), ["biber"],
                auto_install=True, attempted=set(), reporter=Reporter(),
            )
        self.assertEqual(plan.packages, ())
        self.assertIn("absence", plan.rejected[0][1])

    def test_nested_project_override_blocks_a_matching_provider(self) -> None:
        plan = build._dependency_plan(
            Path("/managed"), {"nested/local.sty": ("TeX diagnostic", "diagnostic")},
            {"nested/local.sty": "local-package"}, {"local.sty"}, [],
            auto_install=True, attempted=set(), reporter=Reporter(),
        )
        self.assertEqual(plan.packages, ())

    def test_engine_installation_obeys_shared_denial(self) -> None:
        with (
            patch("texmini.runtime.managed_executable", return_value=None),
            patch("texmini.runtime.authorize_recovery", return_value=RecoveryPlan((), (("xelatex", "denied"),))),
            patch("texmini.runtime.install_tinytex_packages") as install,
            self.assertRaisesRegex(runtime.TexMiniError, "not authorized"),
        ):
            runtime.ensure_tinytex_engine(Path("/managed"), "xelatex", {}, Reporter())
        install.assert_not_called()

    def test_local_inventory_excludes_the_managed_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            root = project / "runtime"
            root.mkdir()
            (root / "managed.sty").write_text("managed")
            local = project / "vendor" / "local.cfg"
            local.parent.mkdir()
            local.write_text("project")
            self.assertEqual(build._local_runtime_names(str(project / "paper.tex"), root), {"local.cfg"})



if __name__ == "__main__":
    unittest.main()
