"""Live archival-bundle gates against a real TinyTeX runtime and the pinned snapshot.

Skipped unless TEXMINI_LIVE_TESTS=1. Every runtime, state directory, and HOME
lives under a temporary directory (or TEXMINI_LIVE_WORKDIR); the user's real
~/.texmini is never used. TEXMINI_LIVE_ASSET_CACHE may hold the pinned TinyTeX
archive to avoid downloading it; TEXMINI_LIVE_REPORT names a JSON report path.

The air-gapped builds start from a runtime directory that does not exist and
take everything from the bundle. In-process, every socket entry point raises.
On macOS the CLI is additionally run as a subprocess under ``sandbox-exec``
with a deny-network profile, which also covers TeX's own subprocesses.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_isolation_live import REFS, _cached_asset_download  # noqa: E402
from texmini import build, bundle, model, runtime  # noqa: E402

LIVE = os.environ.get("TEXMINI_LIVE_TESTS") == "1"
SOURCE_DATE_EPOCH = "1700000000"
PAPER = r"""\documentclass{article}
\usepackage{geometry}
\usepackage{natbib}
\usepackage{lipsum}
\begin{document}
Archival bundle check \citep{knuth}. \lipsum[1]
\bibliographystyle{plainnat}
\bibliography{refs}
\end{document}
"""
DENY_NETWORK = "(version 1)(allow default)(deny network*)"
NETWORK_TARGETS = (
    "socket.socket.connect",
    "socket.socket.connect_ex",
    "socket.create_connection",
    "socket.getaddrinfo",
    "urllib.request.urlopen",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(LIVE, "set TEXMINI_LIVE_TESTS=1 to run live bundle gates")
@unittest.skipIf(os.name != "nt" and shutil.which("perl") is None, "TinyTeX needs Perl on POSIX")
class LiveBundleGateTest(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        configured = os.environ.get("TEXMINI_LIVE_WORKDIR")
        if configured:
            self.work = Path(configured)
            if self.work.exists():
                from texmini.view import remove_tree

                remove_tree(self.work)
            self.work.mkdir(parents=True)
        else:
            self._temporary = tempfile.TemporaryDirectory(prefix="texmini-bundle-live-")
            self.addCleanup(self._temporary.cleanup)
            self.work = Path(self._temporary.name)
        self.report: dict[str, object] = {}

    def _env(self, label: str) -> tuple[Path, dict[str, str]]:
        home = self.work / label
        home.mkdir(exist_ok=True)
        root = home / ".texmini" / "runtimes" / "tl-2026.08" / "TinyTeX"
        return root, {
            "HOME": str(home),
            "TEXMINI_TINYTEX_ROOT": str(root),
            "TEXMINI_PACKAGE_MAP": str(root.parent / "package-map.json"),
            "SOURCE_DATE_EPOCH": SOURCE_DATE_EPOCH,
        }

    def _home(self, label: str, *, online: bool):
        root, env = self._env(label)
        stack = ExitStack()
        stack.enter_context(patch.dict(os.environ, env))
        for name in ("TEXMINI_REPOSITORY", "TEXMINI_ENGINE", "TEXMINI_STATE_DIR",
                     "TEXMINI_LINK_MODE", "TEXMINI_OFFLINE"):
            os.environ.pop(name, None)
        stack.enter_context(patch("pathlib.Path.home", return_value=Path(env["HOME"])))
        calls: list[str] = []
        if online:
            cache = os.environ.get("TEXMINI_LIVE_ASSET_CACHE")
            if cache:
                stack.enter_context(patch(
                    "texmini.runtime._download_runtime_asset",
                    side_effect=_cached_asset_download(Path(cache)),
                ))
        else:
            def blocked(name):
                def fail(*_args, **_kwargs):
                    calls.append(name)
                    raise OSError(f"network blocked by test: {name}")
                return fail

            for target in NETWORK_TARGETS:
                stack.enter_context(patch(target, side_effect=blocked(target)))
        return root, stack, calls

    def _paper(self, label: str, lock_from: Path | None = None) -> Path:
        project = self.work / label
        project.mkdir(parents=True)
        (project / "main.tex").write_text(PAPER, encoding="utf-8")
        (project / "refs.bib").write_text(REFS, encoding="utf-8")
        if lock_from is not None:
            shutil.copyfile(lock_from, project / "texmini.lock")
        return project

    def _build(self, project: Path, **flags) -> model.BuildOutcome:
        previous = Path.cwd()
        try:
            os.chdir(project)
            return build.run_tinytex_backend("pdflatex", True, False, "main.tex", ["main.tex"], **flags)
        finally:
            os.chdir(previous)

    def test_live_bundle_gates(self) -> None:
        # --- Online: lock and build the paper, then bundle it twice ---------
        online_root, stack, _ = self._home("online", online=True)
        with stack:
            paper = self._paper("paper")
            self.assertEqual(self._build(paper, lock=True).returncode, 0, "--lock")
            lock_text = (paper / "texmini.lock").read_text(encoding="utf-8")
            self.assertIn('"lipsum"', lock_text)
            online = self._build(paper, locked=True, reproducible=True)
            self.assertEqual(online.returncode, 0, "online --locked --reproducible")
            online_pdf = _sha256(paper / "main.pdf")
            first = bundle.create_bundle(paper / "main.tex", self.work / "b1" / "paper.tar",
                                         include_runtime=True)
            second = bundle.create_bundle(paper / "main.tex", self.work / "b2" / "paper.tar",
                                          include_runtime=True)
        self.assertEqual(first.sha256, second.sha256, "bundle is not byte-identical")
        names = sorted(member["path"] for member in first.index["members"])
        self.report["bundle"] = {
            "sha256_run1": first.sha256,
            "sha256_run2": second.sha256,
            "size": first.size,
            "members": names,
            "platforms": first.index["platforms"],
        }

        # --- Air-gapped, in-process: fresh runtime, sockets blocked -----------
        fresh_root, stack, calls = self._home("fresh", online=False)
        with stack:
            self.assertFalse(fresh_root.exists())
            fresh_paper = self._paper("fresh-paper", paper / "texmini.lock")
            fresh = self._build(fresh_paper, locked=True, reproducible=True, bundle=first.output)
            self.assertEqual(fresh.returncode, 0, fresh)
            fresh_pdf = _sha256(fresh_paper / "main.pdf")
        self.assertEqual(calls, [], "network was attempted during the bundle build")
        self.report["in_process"] = {
            "online_pdf_sha256": online_pdf,
            "bundle_pdf_sha256": fresh_pdf,
            "online_view": online.runtime_view,
            "bundle_view": fresh.runtime_view,
            "network_attempts": calls,
        }
        self.assertEqual(fresh_pdf, online_pdf)
        self.assertEqual(fresh.runtime_view, online.runtime_view)

        # --- Air-gapped, OS-enforced: sandbox-exec deny-network subprocess ------
        sandbox = shutil.which("sandbox-exec") if sys.platform == "darwin" else None
        if sandbox is None:
            self.report["sandbox"] = "sandbox-exec unavailable on this host; skipped"
        else:
            probe = subprocess.run(
                [sandbox, "-p", DENY_NETWORK, sys.executable, "-c",
                 "import socket\n"
                 "s = socket.socket()\n"
                 "s.settimeout(5)\n"
                 "try:\n s.connect(('1.1.1.1', 443)); print('connected')\n"
                 "except OSError as e:\n print('blocked', e)\n"],
                capture_output=True, text=True, check=False,
            )
            self.assertIn("blocked", probe.stdout, probe.stdout + probe.stderr)
            sandbox_root, env = self._env("sandbox")
            sandbox_paper = self._paper("sandbox-paper", paper / "texmini.lock")
            child_env = {k: v for k, v in os.environ.items() if not k.startswith("TEXMINI_")}
            child_env.update(env)
            result = subprocess.run(
                [sandbox, "-p", DENY_NETWORK, sys.executable, "-c",
                 "import sys; from texmini.cli import main; raise SystemExit(main(sys.argv[1:]))",
                 "--locked", "--reproducible", "--bundle", str(first.output), "main.tex"],
                cwd=sandbox_paper, env=child_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            sandbox_pdf = _sha256(sandbox_paper / "main.pdf")
            self.report["sandbox"] = {
                "probe": probe.stdout.strip(),
                "bundle_pdf_sha256": sandbox_pdf,
                "returncode": result.returncode,
            }
            self.assertEqual(sandbox_pdf, online_pdf)
            self.assertTrue(sandbox_root.is_dir())

        # --- Tamper: flip one byte inside the lipsum container ------------------
        tampered = self.work / "tampered.tar"
        shutil.copyfile(first.output, tampered)
        with tarfile.open(tampered, "r:") as archive:
            member = archive.getmember("tlnet/archive/lipsum.tar.xz")
            offset = member.offset_data + member.size // 2
        with tampered.open("r+b") as handle:
            handle.seek(offset)
            byte = handle.read(1)
            handle.seek(offset)
            handle.write(bytes([byte[0] ^ 0x01]))
        tamper_root, stack, calls = self._home("tamper", online=False)
        with stack:
            tamper_paper = self._paper("tamper-paper", paper / "texmini.lock")
            outcome = self._build(tamper_paper, locked=True, reproducible=True, bundle=tampered)
        self.assertEqual(outcome.failure_kind, model.FailureKind.INTEGRITY, outcome)
        self.assertIn("tlnet/archive/lipsum.tar.xz", outcome.primary_error.message)
        self.assertFalse(tamper_root.exists())
        self.assertFalse((tamper_paper / "main.pdf").exists())
        self.report["tamper"] = {
            "failure_kind": outcome.failure_kind.value,
            "message": outcome.primary_error.message,
        }

        report_path = os.environ.get("TEXMINI_LIVE_REPORT")
        if report_path:
            Path(report_path).write_text(json.dumps(self.report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(self.report, indent=2))


if __name__ == "__main__":
    unittest.main()
