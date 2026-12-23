from __future__ import annotations

import hashlib
import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "render_homebrew_formula.py"
FORMULA_PATH = ROOT / "packaging" / "homebrew" / "texmini.rb"


def _load_renderer():
    spec = importlib.util.spec_from_file_location("render_homebrew_formula", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HomebrewFormulaTest(unittest.TestCase):
    def test_checked_in_formula_matches_uv_lock_and_valid_ruby(self) -> None:
        self.assertTrue(FORMULA_PATH.is_file(), f"Missing {FORMULA_PATH}")
        formula = FORMULA_PATH.read_text(encoding="utf-8")
        renderer = _load_renderer()
        pygments_url, pygments_sha256 = renderer.parse_uv_lock_sdist(
            ROOT / "uv.lock", "pygments"
        )

        self.assertIn("class Texmini < Formula", formula)
        self.assertIn("include Language::Python::Virtualenv", formula)
        self.assertIn("virtualenv_install_with_resources", formula)
        self.assertIn(f'url "{pygments_url}"', formula)
        self.assertIn(f'sha256 "{pygments_sha256}"', formula)
        self.assertIn('shell_output("#{bin}/texmini --version")', formula)
        self.assertIn('shell_output("#{bin}/texmini --help")', formula)

        ruby = shutil.which("ruby")
        if ruby is not None:
            result = subprocess.run(
                [ruby, "-c", str(FORMULA_PATH)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)

    def test_renderer_is_deterministic_from_sdist_and_uv_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            sdist = tmp / "texmini-0.8.1.tar.gz"
            payload = b"synthetic-sdist-payload"
            sdist.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()
            output_a = tmp / "a.rb"
            output_b = tmp / "b.rb"

            for output in (output_a, output_b):
                result = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPT_PATH),
                        "--sdist",
                        str(sdist),
                        "-o",
                        str(output),
                    ],
                    cwd=ROOT,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout)

            rendered_a = output_a.read_text(encoding="utf-8")
            rendered_b = output_b.read_text(encoding="utf-8")
            self.assertEqual(rendered_a, rendered_b)
            self.assertIn(
                'url "https://files.pythonhosted.org/packages/source/t/texmini/texmini-0.8.1.tar.gz"',
                rendered_a,
            )
            self.assertIn(f'sha256 "{expected_sha}"', rendered_a)

            ruby = shutil.which("ruby")
            if ruby is not None:
                check = subprocess.run(
                    [ruby, "-c", str(output_a)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    check=False,
                )
                self.assertEqual(check.returncode, 0, check.stdout)

    def test_renderer_rejects_invalid_inputs(self) -> None:
        renderer = _load_renderer()
        good_sha = "0" * 64
        with self.assertRaises(ValueError):
            renderer.render_formula(
                version="0.8.1-dev",
                sdist_sha256=good_sha,
                pygments_url="https://example.org/pygments.tar.gz",
                pygments_sha256=good_sha,
            )
        with self.assertRaises(ValueError):
            renderer.render_formula(
                version="0.8.1",
                sdist_sha256="not-a-sha",
                pygments_url="https://example.org/pygments.tar.gz",
                pygments_sha256=good_sha,
            )
        with self.assertRaises(ValueError):
            renderer.render_formula(
                version="0.8.1",
                sdist_sha256=good_sha,
                pygments_url="http://insecure.example.org/pygments.tar.gz",
                pygments_sha256=good_sha,
            )

    def test_release_workflow_gates_homebrew_publish_on_tap_repo_var(self) -> None:
        workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("publish-homebrew:", workflow)
        self.assertIn("vars.HOMEBREW_TAP_REPO != ''", workflow)
        self.assertIn("secrets.HOMEBREW_TAP_DEPLOY_KEY", workflow)
        self.assertIn("scripts/render_homebrew_formula.py", workflow)


if __name__ == "__main__":
    unittest.main()
