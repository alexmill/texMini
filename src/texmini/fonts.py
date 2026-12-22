import json
import os
import re
from importlib.resources import files
from pathlib import Path
from typing import Iterable

from .project import strip_tex_comments

SYSTEM_FONT_EXTENSIONS = frozenset(
    {".ttf", ".otf", ".ttc", ".dfont", ".pfb", ".pfa", ".woff", ".woff2"}
)
_LOG_FONT_PATH_PATTERN = re.compile(
    r"(?:^|[\s<(\[\"'=])((?:/|[A-Za-z]:[\\/])[^<>()\[\]\"'\r\n,;:]+?\.(?:ttf|otf|ttc|dfont|pfb|pfa|woff2?))(?=$|[\s>)\],;:\"'@])",
    re.IGNORECASE,
)


def _is_within_allowed_roots(
    candidate: Path, allowed_roots: tuple[Path, ...]
) -> bool:
    for allowed in allowed_roots:
        try:
            if candidate.is_relative_to(allowed):
                return True
        except ValueError:
            continue
    return False


def _normalize_candidate_path(raw: str, base_dir: Path | None = None) -> Path:
    path = Path(raw)
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    try:
        return path.resolve()
    except OSError:
        return Path(os.path.normpath(os.fspath(path)))


def detect_system_font_leaks(
    root: Path,
    recorder_path: Path,
    log_path: Path,
    project_root: Path | None = None,
    extra_roots: Iterable[Path] = (),
) -> list[str]:
    """Return sorted font paths loaded outside the managed runtime and project tree.

    ``extra_roots`` names further managed locations, such as the shared runtime
    and package store that an isolated locked view links into.
    """
    allowed_roots: list[Path] = [root.resolve()]
    allowed_roots.extend(Path(path).resolve() for path in extra_roots)
    if project_root is not None:
        allowed_roots.append(project_root.resolve())
    allowed = tuple(allowed_roots)

    leaked: set[str] = set()

    if recorder_path.is_file():
        recorded = recorder_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()
        base_dir = recorder_path.parent.resolve()
        for line in recorded:
            if line.startswith("PWD "):
                pwd = Path(line[4:].strip())
                if pwd.is_absolute():
                    base_dir = pwd.resolve()
                continue
            if not line.startswith("INPUT "):
                continue
            raw = line[6:].strip()
            if not raw or Path(raw).suffix.lower() not in SYSTEM_FONT_EXTENSIONS:
                continue
            candidate = _normalize_candidate_path(raw, base_dir)
            if not _is_within_allowed_roots(candidate, allowed):
                leaked.add(os.fspath(candidate))

    if log_path.is_file():
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        for match in _LOG_FONT_PATH_PATTERN.finditer(log_text):
            raw = match.group(1).strip()
            if not raw:
                continue
            candidate = _normalize_candidate_path(raw)
            if not _is_within_allowed_roots(candidate, allowed):
                leaked.add(os.fspath(candidate))

    return sorted(leaked)


def scalable_font_candidates(
    root: Path, log_path: Path, recorder_path: Path, source_paths: Iterable[Path]
) -> list[str]:
    if not log_path.is_file() or not recorder_path.is_file():
        return []
    log = log_path.read_text(encoding="utf-8", errors="replace")
    if not re.search(
        r"pdfTeX error \(font expansion\):\s*"
        r"auto expansion is only possible with scalable fonts", log,
    ):
        return []
    for path in source_paths:
        source = strip_tex_comments(path.read_text(encoding="utf-8", errors="replace"))
        if re.search(r"\\pdfmap(?:file|line)\b", source):
            return []

    recorded = recorder_path.read_text(encoding="utf-8", errors="replace").splitlines()
    directories = [Path(line[4:]) for line in recorded if line.startswith("PWD ")]
    if not directories:
        return []
    inputs = {
        (directories[0] / line[6:]).resolve()
        for line in recorded if line.startswith("INPUT ")
    }
    maps = [path for path in inputs if path.suffix == ".map"]
    managed_root = root.resolve()
    if not maps or any(not path.is_relative_to(managed_root) for path in maps):
        return []
    mapped_fonts: set[str] = set()
    for path in maps:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith(("%", "#")):
                mapped_fonts.add(line.split()[0])

    # The catalog records upstream metric-to-outline relationships. A failed
    # build must actually have loaded the managed metric without a map entry;
    # the caller still verifies absence and resolves the outline's provider.
    catalog = json.loads(files("texmini").joinpath("font_resources.json").read_text())
    outlines = catalog["outlines"]
    return sorted({
        outlines[path.stem]
        for path in inputs
        if path.suffix == ".tfm"
        and path.is_relative_to(managed_root)
        and path.stem not in mapped_fonts
        and path.stem in outlines
    })
