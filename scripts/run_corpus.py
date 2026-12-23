#!/usr/bin/env python3
"""Run the real-world LaTeX stress-test corpus against texMini.

For every passing corpus project in tests/corpus/manifest.json, executes:
  1. Adaptive build + --lock -> writes texmini.lock.
  2. Clean isolated --locked --reproducible --receipt -> zero host leaks,
     zero incomplete-PDF warnings, receipt + PDF SHA-256 recorded.
  3. texmini verify --json -> passes with byte-identical PDF SHA-256.
  4. texmini bundle -> texmini verify --bundle <bundle> into a fresh state
     directory with network disabled against a clean baseline runtime ->
     passes with the exact same PDF SHA-256.

For intentional host-leak projects (expect == "hermetic_violation"), verifies
that --locked --reproducible rejects the build with a hermetic violation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = ROOT / "tests" / "corpus"
DEFAULT_WORKDIR = ROOT / "tmp" / "corpus-work"
SOURCE_DATE_EPOCH = "1767225600"

HOST_FONT_CANDIDATES = (
    # macOS standard system fonts (.ttf / .otf)
    Path("/System/Library/Fonts/Supplemental/Courier New.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    Path("/System/Library/Fonts/Supplemental/Times New Roman.ttf"),
    Path("/System/Library/Fonts/Monaco.ttf"),
    Path("/Library/Fonts/Arial.ttf"),
    # Linux standard system fonts
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf"),
    Path("/usr/share/fonts/opentype/noto/NotoSerif-Regular.ttf"),
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_host_font() -> Path:
    for candidate in HOST_FONT_CANDIDATES:
        if candidate.is_file():
            return candidate
    for search_root in (Path("/System/Library/Fonts"), Path("/usr/share/fonts")):
        if not search_root.is_dir():
            continue
        for ext in ("*.ttf", "*.otf"):
            found = next(search_root.rglob(ext), None)
            if found is not None and found.is_file():
                return found
    raise RuntimeError("Could not locate any host OS .ttf/.otf font for leak test.")


def run_texmini(
    argv: list[str],
    *,
    cwd: Path,
    runtime_root: Path,
    state_dir: Path,
    package_map: Path,
    offline: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["TEXMINI_TINYTEX_ROOT"] = os.fspath(runtime_root)
    env["TEXMINI_STATE_DIR"] = os.fspath(state_dir)
    env["TEXMINI_PACKAGE_MAP"] = os.fspath(package_map)
    env["SOURCE_DATE_EPOCH"] = SOURCE_DATE_EPOCH
    env["TZ"] = "UTC"
    for var in ("TEXMINI_ENGINE", "TEXMINI_CLEAN", "TEXMINI_REPRODUCIBLE", "TEXMINI_AUTO_INSTALL"):
        env.pop(var, None)
    if offline:
        env["TEXMINI_OFFLINE"] = "1"
        # Belt-and-suspenders: block accidental urllib/proxy egress too.
        env["http_proxy"] = "http://127.0.0.1:9"
        env["https_proxy"] = "http://127.0.0.1:9"
        env["HTTP_PROXY"] = "http://127.0.0.1:9"
        env["HTTPS_PROXY"] = "http://127.0.0.1:9"
        env["NO_PROXY"] = ""
    else:
        env.pop("TEXMINI_OFFLINE", None)
    command = [sys.executable, "-m", "texmini.cli", *argv]
    env["PYTHONPATH"] = os.fspath(ROOT / "src") + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def copy_project_clean(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    (dst / ".git").mkdir(exist_ok=True)


def prepare_host_font_case(project_dir: Path, document: str) -> Path:
    font = find_host_font()
    tex_path = project_dir / document
    text = tex_path.read_text(encoding="utf-8")
    text = text.replace("__HOST_FONT_NAME__", font.name)
    text = text.replace("__HOST_FONT_DIR__", os.fspath(font.parent) + "/")
    tex_path.write_text(text, encoding="utf-8")
    return font


def ensure_runtimes(workdir: Path) -> tuple[Path, Path, Path, Path]:
    online_dir = workdir / "online"
    online_root = online_dir / "TinyTeX"
    online_map = online_dir / "package-map.json"
    pristine_dir = workdir / "pristine"
    pristine_root = pristine_dir / "TinyTeX"
    pristine_map = pristine_dir / "package-map.json"

    if not online_root.exists():
        print(f"Installing online TinyTeX runtime into {online_root}...")
        res = run_texmini(
            ["install-tinytex"],
            cwd=ROOT,
            runtime_root=online_root,
            state_dir=online_dir,
            package_map=online_map,
        )
        if res.returncode != 0:
            raise RuntimeError(f"install-tinytex failed:\n{res.stdout}\n{res.stderr}")

    if not pristine_root.exists():
        print(f"Installing clean pristine baseline runtime into {pristine_root}...")
        # Install a second untouched baseline so offline bundle builds never see
        # packages installed adaptively into online_root.
        res = run_texmini(
            ["install-tinytex"],
            cwd=ROOT,
            runtime_root=pristine_root,
            state_dir=pristine_dir,
            package_map=pristine_map,
        )
        if res.returncode != 0:
            raise RuntimeError(f"pristine install-tinytex failed:\n{res.stdout}\n{res.stderr}")

    return online_root, online_dir, online_map, pristine_root


def run_passing_case(
    case: dict[str, object],
    *,
    workdir: Path,
    online_root: Path,
    online_state: Path,
    online_map: Path,
    pristine_root: Path,
    test_include_runtime: bool = False,
) -> dict[str, object]:
    case_id = str(case["id"])
    doc = str(case["document"])
    engine = case.get("engine")
    extra_args = [str(a) for a in case.get("extra_args", [])]
    src_dir = CORPUS_DIR / case_id
    run_dir = workdir / "runs" / case_id
    stage1 = run_dir / "stage1"
    stage2 = run_dir / "stage2"
    bundle_path = workdir / "bundles" / f"{case_id}-bundle.tar"
    offline_state = workdir / "offline" / case_id / "state"
    if offline_state.exists():
        shutil.rmtree(offline_state)
    offline_state.mkdir(parents=True, exist_ok=True)
    bundle_path.parent.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    info: dict[str, object] = {"id": case_id, "expect": "pass", "ok": False, "stages": {}}

    # Stage 1: Adaptive build + --lock
    copy_project_clean(src_dir, stage1)
    lock_argv = ["--lock"]
    if engine:
        lock_argv.extend(["--engine", str(engine)])
    lock_argv.extend(extra_args)
    lock_argv.append(doc)
    res1 = run_texmini(
        lock_argv,
        cwd=stage1,
        runtime_root=online_root,
        state_dir=online_state,
        package_map=online_map,
    )
    lock_file = stage1 / "texmini.lock"
    info["stages"]["1_lock"] = {"returncode": res1.returncode, "lock_exists": lock_file.is_file()}
    if res1.returncode != 0 or not lock_file.is_file():
        info["error"] = f"Stage 1 (--lock) failed (rc={res1.returncode}):\n{res1.stdout}\n{res1.stderr}"
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info

    # Stage 2: Clean isolated --locked --reproducible --receipt
    copy_project_clean(src_dir, stage2)
    shutil.copyfile(lock_file, stage2 / "texmini.lock")
    receipt_path = stage2 / f"{Path(doc).stem}.receipt.json"
    locked_argv = ["--locked", "--reproducible", f"--receipt={receipt_path.name}", *extra_args, doc]
    res2 = run_texmini(
        locked_argv,
        cwd=stage2,
        runtime_root=online_root,
        state_dir=online_state,
        package_map=online_map,
    )
    if res2.returncode != 0 or not receipt_path.is_file():
        info["stages"]["2_locked_receipt"] = {"returncode": res2.returncode}
        info["error"] = (
            f"Stage 2 (--locked --reproducible --receipt) failed (rc={res2.returncode}):\n"
            f"{res2.stdout}\n{res2.stderr}"
        )
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info

    receipt_data = json.loads(receipt_path.read_text(encoding="utf-8"))
    pdf_path = stage2 / receipt_data["pdf"]
    if not pdf_path.is_file():
        info["error"] = f"Stage 2 produced receipt naming {receipt_data['pdf']}, but PDF is missing."
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info
    pdf_sha = sha256_file(pdf_path)
    if pdf_sha != receipt_data["pdf_sha256"]:
        info["error"] = f"Stage 2 PDF sha256 mismatch: disk={pdf_sha} vs receipt={receipt_data['pdf_sha256']}"
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info
    if receipt_data.get("host_leaks"):
        info["error"] = f"Stage 2 recorded host leaks: {receipt_data['host_leaks']}"
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info
    info["stages"]["2_locked_receipt"] = {
        "returncode": 0,
        "pdf": receipt_data["pdf"],
        "pdf_sha256": pdf_sha,
        "packages": len(receipt_data["packages"]),
    }

    # Stage 3: texmini verify --json
    verify_argv = ["verify", "--json", f"--receipt={receipt_path.name}", doc]
    res3 = run_texmini(
        verify_argv,
        cwd=stage2,
        runtime_root=online_root,
        state_dir=online_state,
        package_map=online_map,
    )
    try:
        verify_report = json.loads(res3.stdout)
    except ValueError as exc:
        info["error"] = f"Stage 3 (verify --json) emitted invalid JSON ({exc}):\n{res3.stdout}\n{res3.stderr}"
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info
    if res3.returncode != 0 or verify_report.get("status") != "verified":
        info["stages"]["3_verify"] = {"returncode": res3.returncode, "status": verify_report.get("status")}
        info["error"] = f"Stage 3 (verify --json) failed:\n{json.dumps(verify_report, indent=2)}\n{res3.stderr}"
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info
    sha_check = next((c for c in verify_report["checks"] if c["name"] == "pdf_sha256"), {})
    if sha_check.get("detail") != pdf_sha:
        info["error"] = f"Stage 3 pdf_sha256 check detail {sha_check} != {pdf_sha}"
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info
    info["stages"]["3_verify"] = {"returncode": 0, "status": "verified", "pdf_sha256": pdf_sha}

    # Stage 4: texmini bundle -> texmini verify --bundle <bundle> into fresh state dir with network disabled
    bundle_argv = ["bundle", "--json", "-o", os.fspath(bundle_path)]
    if test_include_runtime:
        bundle_argv.append("--include-runtime")
    bundle_argv.append(doc)
    res4a = run_texmini(
        bundle_argv,
        cwd=stage2,
        runtime_root=online_root,
        state_dir=online_state,
        package_map=online_map,
    )
    if res4a.returncode != 0 or not bundle_path.is_file():
        info["error"] = f"Stage 4a (bundle) failed (rc={res4a.returncode}):\n{res4a.stdout}\n{res4a.stderr}"
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info

    if test_include_runtime:
        offline_runtime = workdir / "offline" / case_id / "TinyTeX"
        if offline_runtime.exists():
            shutil.rmtree(offline_runtime)
    else:
        offline_runtime = pristine_root

    offline_verify_argv = [
        "verify",
        "--json",
        f"--receipt={receipt_path.name}",
        "--bundle",
        os.fspath(bundle_path),
        doc,
    ]
    res4b = run_texmini(
        offline_verify_argv,
        cwd=stage2,
        runtime_root=offline_runtime,
        state_dir=offline_state,
        package_map=offline_state / "package-map.json",
        offline=True,
    )
    try:
        offline_report = json.loads(res4b.stdout)
    except ValueError as exc:
        info["error"] = (
            f"Stage 4b (offline verify --bundle) emitted invalid JSON ({exc}):\n"
            f"{res4b.stdout}\n{res4b.stderr}"
        )
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info
    if res4b.returncode != 0 or offline_report.get("status") != "verified":
        info["stages"]["4_offline_bundle_verify"] = {
            "returncode": res4b.returncode,
            "status": offline_report.get("status"),
        }
        info["error"] = (
            f"Stage 4b (offline verify --bundle) failed:\n"
            f"{json.dumps(offline_report, indent=2)}\n{res4b.stderr}"
        )
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info
    offline_sha_check = next((c for c in offline_report["checks"] if c["name"] == "pdf_sha256"), {})
    if offline_sha_check.get("detail") != pdf_sha:
        info["error"] = f"Stage 4b pdf_sha256 mismatch: {offline_sha_check} != {pdf_sha}"
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info

    info["stages"]["4_offline_bundle_verify"] = {
        "returncode": 0,
        "status": "verified",
        "pdf_sha256": pdf_sha,
        "include_runtime": test_include_runtime,
        "bundle_bytes": bundle_path.stat().st_size,
    }
    info["ok"] = True
    info["elapsed_seconds"] = round(time.monotonic() - started, 2)
    return info


def run_hermetic_rejection_case(
    case: dict[str, object],
    *,
    workdir: Path,
    online_root: Path,
    online_state: Path,
    online_map: Path,
) -> dict[str, object]:
    case_id = str(case["id"])
    doc = str(case["document"])
    engine = case.get("engine")
    extra_args = [str(a) for a in case.get("extra_args", [])]
    src_dir = CORPUS_DIR / case_id
    run_dir = workdir / "runs" / case_id
    stage1 = run_dir / "stage1"

    started = time.monotonic()
    info: dict[str, object] = {
        "id": case_id,
        "expect": "hermetic_violation",
        "ok": False,
        "stages": {},
    }

    copy_project_clean(src_dir, stage1)
    if case_id == "18_host_leak_os_font":
        host_font = prepare_host_font_case(stage1, doc)
        info["host_font"] = os.fspath(host_font)

    lock_argv = ["--lock"]
    if engine:
        lock_argv.extend(["--engine", str(engine)])
    lock_argv.extend(extra_args)
    lock_argv.append(doc)
    res1 = run_texmini(
        lock_argv,
        cwd=stage1,
        runtime_root=online_root,
        state_dir=online_state,
        package_map=online_map,
    )
    lock_file = stage1 / "texmini.lock"
    info["stages"]["1_lock"] = {"returncode": res1.returncode, "lock_exists": lock_file.is_file()}
    if res1.returncode != 0 or not lock_file.is_file():
        info["error"] = f"Stage 1 (--lock) failed (rc={res1.returncode}):\n{res1.stdout}\n{res1.stderr}"
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info

    locked_argv = ["--locked", "--reproducible", *extra_args, doc]
    res2 = run_texmini(
        locked_argv,
        cwd=stage1,
        runtime_root=online_root,
        state_dir=online_state,
        package_map=online_map,
    )
    combined = (res2.stdout or "") + "\n" + (res2.stderr or "")
    rejected = res2.returncode != 0 and (
        "Hermetic locked build rejected" in combined
        or "Hermetic locked builds disallow host-environment dependencies" in combined
    )
    info["stages"]["2_hermetic_reject"] = {
        "returncode": res2.returncode,
        "rejected": rejected,
        "stderr_head": (res2.stderr or "").splitlines()[:4],
    }
    if not rejected:
        info["error"] = (
            f"Expected hermetic rejection under --locked --reproducible, got rc={res2.returncode}:\n"
            f"{combined}"
        )
        info["elapsed_seconds"] = round(time.monotonic() - started, 2)
        return info

    info["ok"] = True
    info["elapsed_seconds"] = round(time.monotonic() - started, 2)
    return info


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the real-world texMini stress-test corpus.")
    parser.add_argument(
        "--workdir",
        type=Path,
        default=DEFAULT_WORKDIR,
        help=f"Working directory for runtimes, builds, and bundles (default: {DEFAULT_WORKDIR}).",
    )
    parser.add_argument(
        "--filter",
        action="append",
        default=[],
        help="Run only corpus case IDs matching this substring (repeatable).",
    )
    parser.add_argument(
        "--include-runtime-all",
        action="store_true",
        help="Test --include-runtime into a brand-new runtime root for every passing case.",
    )
    args = parser.parse_args(argv)

    manifest = json.loads((CORPUS_DIR / "manifest.json").read_text(encoding="utf-8"))
    cases: list[dict[str, object]] = manifest["cases"]
    if args.filter:
        cases = [
            c for c in cases
            if any(f in str(c["id"]) for f in args.filter)
        ]
        if not cases:
            print(f"No corpus cases matched filters: {args.filter}", file=sys.stderr)
            return 2

    workdir = args.workdir.resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    online_root, online_state, online_map, pristine_root = ensure_runtimes(workdir)

    results: list[dict[str, object]] = []
    passed = 0
    failed = 0
    for idx, case in enumerate(cases):
        case_id = str(case["id"])
        expect = str(case["expect"])
        print(f"[{idx + 1}/{len(cases)}] {case_id} ({expect})...", flush=True)
        if expect == "pass":
            test_include_runtime = args.include_runtime_all or case_id == "01_ieee_twocol"
            res = run_passing_case(
                case,
                workdir=workdir,
                online_root=online_root,
                online_state=online_state,
                online_map=online_map,
                pristine_root=pristine_root,
                test_include_runtime=test_include_runtime,
            )
        elif expect == "hermetic_violation":
            res = run_hermetic_rejection_case(
                case,
                workdir=workdir,
                online_root=online_root,
                online_state=online_state,
                online_map=online_map,
            )
        else:
            raise ValueError(f"Unknown expect value: {expect!r}")
        results.append(res)
        if res["ok"]:
            passed += 1
            print(f"  PASS ({res['elapsed_seconds']}s)", flush=True)
        else:
            failed += 1
            print(f"  FAIL ({res['elapsed_seconds']}s)\n{res.get('error', '')}", flush=True)

    report = {
        "total": len(results),
        "passed": passed,
        "failed": failed,
        "results": results,
    }
    report_path = workdir / "report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\nCorpus summary: {passed}/{len(results)} passed, {failed} failed. Report: {report_path}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
