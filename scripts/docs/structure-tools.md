# Structure Sweeper Tools

`scripts/structure/{quality_budget,locality}.py`, [`scripts/rules/language/path_imports.py`](../rules/language/path_imports.py) and the [`scripts/rules/state/ambient_state/`](../rules/state/ambient_state) package are the
pre-commit `lint-code-structure` gate's own scanner modules — see
[scripts/lint/ — Code and AST Safety Lints](../lint/docs/lint.md) — and
`placement.py`, `placement_evidence.py` and `imports/` are the reference and import-fact
modules behind the tests-location proof and CI test selection.
`tests_location.py` (with `tests_location_allowed.py` and, for `--suggest`,
`tests_location_suggest.py`) is the runnable gate that keeps new tests out of the
top-level `tests/` ([Tests-location lint](../lint/docs/tests-location.md)).

## Shared static imports

`scripts/structure/imports/` owns package anchors, normalized import clauses,
local bindings and direct module dependencies. Locality, empirical direction,
placement and patch collectors consume those facts. `from pkg import module`
selects a submodule when it exists; imported members depend on their import
door, without following re-exported values. Dependencies are deduplicated per
clause while preserving all local aliases. Function-local imports count.

Invalid relative imports raise `InvalidRelativeImportError` with file and line
instead of becoming repository-root edges or subject-free successful checks.
No package anchor is guessed for callers without a source path. Dynamic import
strings and patch/path evidence remain collector-specific; this parser does
not execute Python. The version-3 cache stores normalized statements, not
resolved module edges, so current-tree resolution still applies on cache hits.

Import-linter and `pyproject.toml` still own architectural direction. The
shared parser supplies static facts for structure tools, not a replacement
architecture checker or Python interpreter.

`scripts/rules/meizel_adapter.py` is the single adapter boundary between
`scripts/` (plus `tests/ci/`) and `meizel.api`; see
[meizel-adapter](meizel-adapter.md) for the before/after inventory and Phase 3b
migration contract.

Parent: [scripts](scripts.md).

AST and filesystem observations are explicit inputs: `local_nodes` takes its
child iterator, `production_imports` takes its UTF-8 source reader, and the code
structure gate takes its parser. The callers supply the standard operations;
tests can count reads or parses without changing process-wide stdlib behavior.
The AST and quality checks still share one parse, and unchanged cached files
are not read again.
