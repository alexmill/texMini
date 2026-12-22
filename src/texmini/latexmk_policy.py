"""Which latexmk pass-through arguments locked builds and receipts accept.

Two policies, both structural (they look only at argument tokens):

* Locked builds reject arguments that replace or extend the TeX engine command
  (``-pdflatex=...``, ``-latexoption=...``, ``-e``, ``-r``, pretex code, ...)
  unless texmini.lock records ``shell_escape: true``: any of them can turn on
  ``\\write18`` without the lock saying so.
* A receipt records, and ``texmini verify`` replays, only arguments that
  legitimately change the PDF's bytes and are safe to replay from a file that
  someone else wrote. That set is ``-jobname=NAME`` with a plain file name:
  pdfTeX derives the PDF ``/ID`` and the output file name from the job name.
  Everything else either cannot change the PDF (viewer, interaction, and
  SyncTeX options), is decided elsewhere (the engine comes from texmini.lock),
  or can run code or write outside the build (``-e``, ``-r``, engine command
  overrides, ``-outdir``/``-auxdir``/``-output-directory``, pretex code).
"""

from __future__ import annotations

import re
from typing import Sequence

from .model import TexMiniError

SHELL_ESCAPE_OPTIONS = frozenset({"shell-escape", "enable-write18"})
# latexmk options whose value replaces or extends the engine command line, or
# that load Perl code that can.
_ENGINE_OVERRIDE_OPTIONS = (
    "latexoption",
    "latex",
    "pdflatex",
    "lualatex",
    "xelatex",
    "dvilualatex",
    "pretex",
    "usepretex",
    "e",
    "r",
)
# latexmk engine selectors: under --locked the engine comes from texmini.lock.
_ENGINE_SELECTORS = frozenset(
    {"pdf", "pdflua", "pdfxe", "pdfdvi", "pdfps", "dvi", "dvilua", "ps", "xdv"}
)
_JOBNAME = re.compile(r"--?jobname=([A-Za-z0-9][A-Za-z0-9_+-]*(?:\.[A-Za-z0-9_+-]+)*)")
_MAX_JOBNAME = 128


def _option(arg: str) -> tuple[str, str | None] | None:
    if not arg.startswith("-") or arg == "-":
        return None
    name, separator, value = arg.lstrip("-").partition("=")
    return name, (value if separator else None)


def is_shell_escape_argument(arg: str) -> bool:
    parsed = _option(arg)
    return parsed is not None and parsed[0] in SHELL_ESCAPE_OPTIONS


def engine_override_arguments(args: Sequence[str]) -> list[str]:
    """Arguments that replace or extend the engine command (rejected by --locked)."""
    found = []
    for arg in args:
        parsed = _option(arg)
        if parsed is None or parsed[0] not in _ENGINE_OVERRIDE_OPTIONS:
            continue
        name, value = parsed
        if value is None and name in {"latex", "pdflatex", "lualatex", "xelatex"}:
            continue  # an engine selector, not a command override
        found.append(arg)
    return found


def engine_selector_arguments(args: Sequence[str]) -> list[str]:
    """latexmk engine selectors (``-pdflua``, ``-xelatex``, ...), rejected by --locked."""
    found = []
    for arg in args:
        parsed = _option(arg)
        if parsed is None:
            continue
        name, value = parsed
        if name in _ENGINE_SELECTORS or (
            value is None and name in {"latex", "pdflatex", "lualatex", "xelatex"}
        ):
            found.append(arg)
    return found


def receipt_jobname(arg: str) -> str | None:
    match = _JOBNAME.fullmatch(arg)
    if match is None or len(match.group(1)) > _MAX_JOBNAME:
        return None
    return match.group(1)


def check_receipt_latexmk_args(args: Sequence[str]) -> tuple[str, ...]:
    """Validate latexmk arguments a receipt may record and verify may replay.

    The single rule used when a receipt is written and when one is read.
    """
    rejected = [arg for arg in args if not isinstance(arg, str) or receipt_jobname(arg) is None]
    if rejected:
        raise TexMiniError(
            "Error: --receipt cannot record the latexmk argument(s) "
            + ", ".join(repr(arg) for arg in rejected)
            + ". A receipt records only -jobname=NAME (a plain file name); build "
            "settings belong in the project latexmkrc, which the receipt hashes."
        )
    if len(args) > 1:
        raise TexMiniError("Error: --receipt records at most one -jobname=NAME argument.")
    return tuple(args)
