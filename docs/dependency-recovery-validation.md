# Dependency Recovery Validation

Validated on macOS on 2026-10-29 with a disposable copy of the managed TinyTeX
runtime, including Babel 26.9. These are real compiler runs, complemented by the
automated ownership, resolution, and retry contract tests. Linux and Windows
integration runs were not performed in this exercise.

Generated documents, PDFs, logs, package caches, and the copied runtime stayed
outside the repository. The shared runtime and the user's original CV were not
modified. Each document's inputs were checked before and after compilation for
identical contents, permissions, and modification times.

## Real-document matrix

| Case | Result | Product boundary exercised |
| --- | --- | --- |
| English Babel plus `textgreek` | Compiled; installed `babel-english`, `cbfonts-fd`, then `cbfonts` | Multiple implicit dependencies can converge through the same retry loop. |
| Babel `polutonikogreek` | Compiled after installing `babel-greek` | Resolve an alias through the installed loader's literal declaration; preserve the requested, deprecated spelling. |
| BibLaTeX `style=nature`, with a citation and bibliography | Compiled; installed `biblatex-nature` and ran the bibliography build | Recover style dependencies without changing the bibliography or style. |
| MakeIndex document with an index entry | Compiled, including the index | Run the declared tool workflow; MakeIndex was already installed. |
| Babel `engliish` typo | Failed with the original Babel error | No spelling correction or guessed language package. |
| Deliberately broken project-local `english.ldf` | Failed with the local definition's error | Do not replace a project-owned definition. |
| Missing document input | Failed with the TeX diagnostic | No substitute project content. |
| `fontspec` under pdfLaTeX | Failed with the package's engine requirement | Do not switch engines. |
| Nonexistent named font under LuaLaTeX | Failed; preserved the multiline fontspec explanation | No system-font installation or font substitution; warn that a produced PDF may be incomplete. |
| `minted` with shell escape disabled | Failed, requesting explicit authorization via the CLI option | Never enable external execution automatically. |
| T1 bitmap fonts with `microtype`, without `cm-super` | Failed with the font-expansion diagnostic | A plausible package remedy is insufficient without a concrete missing resource. |
| LuaLaTeX character U+FFFF, absent from the selected font | Returned failure despite producing a PDF | Missing document content is not a successful build. |

All twelve cases met these expectations after the alias-discovery fix, and all
preserved their inputs. The successful bibliography case used an existing Biber
installation; it did not test downloading Biber from an empty runtime.

## Findings incorporated into the implementation

The initial polytonic Greek run exposed an incorrect assumption that a language
option always names its `.ldf` file. Babel's installed loader supplies the actual
name through `\BabelDefinitionFile`. Reading that literal declaration supports
aliases without maintaining a parallel language table. Local loaders and dynamic
or ambiguous declarations are deliberately excluded from this inference.

The missing-system-font run exposed empty error summaries: some packages put the
entire explanation on continuation lines. Reporting now preserves those lines
when the package or class error heading contains no explanation.

The former automatic `cm-super` installation was removed. A generic font-expansion
failure describes a capability mismatch, not a named missing dependency. This is
an intentional narrowing of automatic recovery, even when installation might help.

## Regression checks

Run `uv run --frozen --group benchmark python -m unittest discover -s tests -v`.
The suite covers named resource extraction, managed alias declarations, available
and project-local resources, ambiguous package providers, disabled installation,
unchanged retries, bounded recovery, source preservation, and diagnostic fidelity.

The admission rule for future discovery adapters remains: identify the requested
resource using a subsystem's defined lookup convention, confirm absence and
ownership, resolve one provider, and retry without changing document intent.

## On-demand scalable font recovery, 2026-11-02

The bitmap-font case above is now recoverable when the recorder identifies a
managed metric with a known upstream outline and no consumed map entry. On a
fresh disposable runtime copy, the original T1/microtype document first failed
with `--no-install` (exit 12), then compiled with installation enabled (exit 0).
The resource lookup connected the recorded `ecrm1000.tfm` to `sfrm1000.pfb`, and
TeX Live resolved that missing outline to `cm-super`. Source contents, permissions,
and modification times were unchanged in both runs.

Regression tests cover unrelated fonts, project-owned metrics, external maps,
explicit map commands, existing map entries, absent recorder evidence, available
outlines, unresolved providers, disabled installation, and unchanged retry arguments.
The generic font-expansion diagnostic alone still does not trigger installation.

## Shared policy validation, 2026-11-02

All dependency installation paths now pass through the same authorization policy,
including preflight, runtime recovery, declared tools, and the selected engine.
A 512-case matrix varies six conditions across eight resources: requirement
evidence, absence, ownership, provider certainty, installation permission, and
whether the provider has already been attempted. Installation is authorized only
when all six conditions hold. Additional tests exercise contradictory evidence,
unsupported actions and tools, explicit local paths, nested project overrides,
available Biber, and central-policy denial at each installation entry point.

The real-document matrix was rerun in a fresh disposable runtime. All thirteen
cases met expectations: five compiled, eight stopped, and all preserved source
contents, permissions, and modification times. The earlier bitmap-font case now
compiled through verified `cm-super` recovery. The additional case used
`\pdfmapline{-ecrm1000}` to explicitly disable a font-map entry; texMini preserved
that choice and surfaced the resulting error without installing or editing maps.
This exercise covered macOS; Linux and Windows integration runs remain outstanding.
