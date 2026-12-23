"""Authorize managed dependency installations from explicit build evidence."""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Iterable


BUILD_TOOL_PACKAGES = {
    "biber": "biber",
    "bibtex": "bibtex",
    "makeglossaries": "glossaries",
    "makeindex": "makeindex",
    "repstopdf": "epstopdf",
    "xindy": "xindy",
}
ENGINE_PACKAGES = {"xelatex": "xetex"}
MANAGED_FILE_EXTENSIONS = frozenset(
    ".sty .cls .bst .bbx .cbx .def .dfu .fd .ldf .map .tfm .pfb .otf .ttf .enc .cfg".split()
)


@dataclass(frozen=True)
class DependencyEvidence:
    resource: str
    kind: str
    required_by: str
    absence: str | None
    ownership: str
    providers: tuple[str, ...]
    provider_basis: str


@dataclass(frozen=True)
class RecoveryPlan:
    packages: tuple[str, ...]
    rejected: tuple[tuple[str, str], ...]


def authorize_recovery(
    evidence: Iterable[DependencyEvidence], *, auto_install: bool,
    attempted: Iterable[str] = (),
) -> RecoveryPlan:
    groups: dict[tuple[str, str], list[DependencyEvidence]] = {}
    for item in evidence:
        groups.setdefault((item.kind, item.resource), []).append(item)
    packages: set[str] = set()
    rejected: list[tuple[str, str]] = []
    attempted = set(attempted)
    for (_, resource), items in groups.items():
        reason = None
        providers = {provider for item in items for provider in item.providers}
        for item in items:
            if not auto_install:
                reason = "automatic installation is disabled"
            elif not item.required_by:
                reason = "no declared or observed requirement"
            elif item.ownership != "managed":
                reason = "resource is project-owned or ownership is uncertain"
            elif item.absence not in {"lookup", "diagnostic"}:
                reason = "absence has not been established"
            elif item.kind == "file":
                name = item.resource.replace("\\", "/")
                if (
                    name.startswith(("./", "/")) or ":" in name
                    or ".." in PurePosixPath(name).parts
                    or ("/" in name and item.absence != "diagnostic")
                    or PurePosixPath(name).suffix.lower() not in MANAGED_FILE_EXTENSIONS
                ):
                    reason = "resource is not a managed file reference"
                elif item.provider_basis != "texlive-file-index":
                    reason = "no authoritative file-provider mapping"
            elif item.kind == "tool":
                expected = {**BUILD_TOOL_PACKAGES, **ENGINE_PACKAGES}.get(item.resource)
                if (
                    expected is None or item.provider_basis != "supported-tool"
                    or item.providers != (expected,)
                ):
                    reason = "tool has no supported managed provider"
            else:
                reason = "unsupported resource kind"
            if reason:
                break
        if reason is None and (
            len(providers) != 1 or any(len(item.providers) != 1 for item in items)
        ):
            reason = "provider is missing or ambiguous"
        if reason is None and any(
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]*", provider)
            for provider in providers
        ):
            reason = "invalid provider name"
        if reason is None and providers & attempted:
            reason = "provider was already attempted"
        if reason:
            rejected.append((resource, reason))
        else:
            packages.update(providers)
    return RecoveryPlan(tuple(sorted(packages)), tuple(rejected))
