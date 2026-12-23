"""Shared file-hashing and TeX/latexmk recorder parsers (.fls and .fdb_latexmk)."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

_FDB_RULE = re.compile(r'^\["')
_FDB_INPUT = re.compile(r'^"([^"\n]+)"\s+\S+\s+\S+\s+\S+\s+"([^"\n]*)"$')
_FDB_NAME = re.compile(r'^"([^"\n]+)"$')
_FDB_GENERATED_SECTIONS = frozenset({"(generated)", "(rewritten before read)"})


@dataclass(frozen=True)
class FlsRecord:
    pwd: str | None
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]


@dataclass(frozen=True)
class FdbRecord:
    inputs: tuple[tuple[str, bool], ...]
    generated: tuple[str, ...]


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_fls(fls_path: Path) -> FlsRecord:
    """Parse a TeX ``-recorder`` ``.fls`` file into PWD, INPUT, and OUTPUT entries."""
    if not fls_path.is_file():
        return FlsRecord(None, (), ())
    pwd: str | None = None
    inputs: list[str] = []
    outputs: list[str] = []
    for line in fls_path.read_text(encoding="utf-8", errors="replace").splitlines():
        kind, separator, value = line.partition(" ")
        value = value.strip()
        if not separator or not value:
            continue
        if kind == "PWD":
            if pwd is None and os.path.isabs(value):
                pwd = value
        elif kind == "INPUT":
            inputs.append(value)
        elif kind == "OUTPUT":
            outputs.append(value)
    return FlsRecord(pwd, tuple(inputs), tuple(outputs))


def parse_fdb_latexmk(fdb_path: Path) -> FdbRecord:
    """Parse ``.fdb_latexmk`` rule inputs and generated file entries.

    Each entry in ``inputs`` is ``(raw_path, from_rule)`` where ``from_rule`` is
    True when another latexmk rule produced that file (non-empty 5th column).
    """
    if not fdb_path.is_file():
        return FdbRecord((), ())
    inputs: list[tuple[str, bool]] = []
    generated: list[str] = []
    section: str | None = None
    for line in fdb_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if _FDB_RULE.match(stripped):
            section = None
            continue
        if stripped.startswith("("):
            section = stripped
            continue
        if section in _FDB_GENERATED_SECTIONS:
            match = _FDB_NAME.fullmatch(stripped)
            if match:
                generated.append(match.group(1))
            continue
        match = _FDB_INPUT.fullmatch(stripped)
        if match:
            inputs.append((match.group(1), bool(match.group(2))))
    return FdbRecord(tuple(inputs), tuple(generated))
