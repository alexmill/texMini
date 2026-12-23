import json
import os
import re
import struct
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


def xdv_native_font_paths(xdv_path: Path) -> list[str]:
    """Return native font file paths recorded in a XeTeX ``.xdv`` postamble.

    XeTeX does not list OpenType/TrueType fonts loaded through HarfBuzz in its
    ``.fls`` recorder file, but every native font used in the document is
    emitted structurally as an ``XDV_DEFINE_NATIVE_FONT`` (opcode 252) record
    between ``POST`` (248) and ``POST_POST`` (249) in the ``.xdv`` file.
    """
    try:
        data = xdv_path.read_bytes()
    except OSError:
        return []
    idx = len(data) - 1
    while idx >= 0 and data[idx] == 223:  # DVI/XDV trailing padding
        idx -= 1
    if idx < 5:
        return []
    fmt_id = data[idx]
    post_ptr = struct.unpack(">I", data[idx - 4 : idx])[0]
    post_post_op = data[idx - 5]
    if fmt_id not in {5, 6, 7} or post_post_op != 249 or post_ptr >= idx - 5 or data[post_ptr] != 248:
        return []
    # POST (248) header is 29 bytes: op(1) + p(4) + num(4) + den(4) + mag(4) + l(4) + u(4) + stack(2) + pages(2)
    pos = post_ptr + 29
    end = idx - 5
    fonts: list[str] = []
    seen: set[str] = set()
    while pos < end:
        op = data[pos]
        pos += 1
        if op == 138:  # NOP
            continue
        if op in {243, 244, 245, 246}:  # FNT_DEF1..4
            k_len = op - 242
            if pos + k_len + 14 > end:
                break
            pos += k_len + 12
            a_len, l_len = data[pos], data[pos + 1]
            pos += 2 + a_len + l_len
            continue
        if op == 252:  # XDV_DEFINE_NATIVE_FONT
            if pos + 11 > end:
                break
            _fontnum, _size, flags = struct.unpack(">IIH", data[pos : pos + 10])
            pos += 10
            ps_len = data[pos]
            pos += 1
            if pos + ps_len > end:
                break
            font_path = data[pos : pos + ps_len].decode("utf-8", errors="replace")
            pos += ps_len
            if fmt_id >= 6:
                if pos + 4 > end:
                    break
                pos += 4  # font index within collection (.ttc)
            else:
                if pos + 1 > end:
                    break
                fam_len = data[pos]
                pos += 1 + fam_len
                if pos + 1 > end:
                    break
                sty_len = data[pos]
                pos += 1 + sty_len
            if flags & 0x0200:  # XDV_FLAG_COLORED
                pos += 4
            if fmt_id < 6 and (flags & 0x0800):  # XDV_FLAG_VARIATIONS (v5 AAT)
                if pos + 2 > end:
                    break
                n_var = struct.unpack(">H", data[pos : pos + 2])[0]
                pos += 2 + 4 * n_var
            if flags & 0x1000:  # XDV_FLAG_EXTEND
                pos += 4
            if flags & 0x2000:  # XDV_FLAG_SLANT
                pos += 4
            if flags & 0x4000:  # XDV_FLAG_EMBOLDEN
                pos += 4
            if font_path and font_path not in seen:
                seen.add(font_path)
                fonts.append(font_path)
            continue
        break
    return fonts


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

    base_dir = recorder_path.parent.resolve()
    if recorder_path.is_file():
        recorded = recorder_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()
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

    xdv_path = recorder_path.with_suffix(".xdv")
    if xdv_path.is_file():
        for raw in xdv_native_font_paths(xdv_path):
            if not raw:
                continue
            candidate = _normalize_candidate_path(raw, base_dir)
            if (
                candidate.suffix.lower() in SYSTEM_FONT_EXTENSIONS
                or candidate.is_file()
            ) and not _is_within_allowed_roots(candidate, allowed):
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
