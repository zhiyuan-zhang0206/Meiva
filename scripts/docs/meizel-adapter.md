# `meizel` Adapter and Phase 3b Migration Contract

`scripts/rules/meizel_adapter.py` is the single adapter boundary between
`scripts/` (plus `tests/ci/`) and `meizel.api`. Pure stdlib contracts consumed
by `strict` rule modules live beside it in `scripts/rules/contracts.py` with
zero `meizel` imports and zero I/O.

Why it lives under `scripts/rules/` instead of `scripts/structure/`:
`scripts/meizel.toml` already declares `"structure" = ["rules"]`, so placing
the adapter in `scripts/rules/` keeps the package graph acyclic, reuses a
directory already covered by `[lint] tooling` in `meizel.policy.toml` and CI's
lint-tooling path filters, and keeps `scripts/rules/` well below the 20-entry
directory cap (6 entries).

## Before -> After (`origin/main` `010ba24362`)

Measured by AST scan of `import meizel` / `from meizel...` across all tracked
`*.py` files:

| Scope | Files | Import entries | Unique symbols |
| --- | ---: | ---: | ---: |
| `scripts/` | `41 -> 1` | `132 -> 13` | `30 -> 13` |
| `tests/` | `2 -> 0` | `3 -> 0` | `3 -> 0` |
| **In-scope total (`scripts/` + `tests/`)** | **`43 -> 1`** | **`135 -> 13`** | **`31 -> 13`** |
| Out-of-scope (`base/log/tests/test_lint_sink_placement.py`) | `1 -> 1` | `4 -> 4` | `4 -> 4` |

`tests/fixtures/static_environment.py` no longer imports `meizel.api.lanes_at`;
it invokes `python -m meizel --repo <root> tests --lane <lane> --json`.
`scripts/hooks/meizel_run.py` calls `git` directly via `subprocess.run` and
imports nothing from `meizel` or `scripts.rules`.

## Eliminated Symbols (18)

- Replaced by pure stdlib/`git`/`tomllib` helpers in `scripts/rules/contracts.py`
  and `scripts/rules/meizel_adapter.py`:
  - `meizel.is_test_path`
  - `meizel.api.lint_common`
  - `meizel.api.SourceTree`, `meizel.api.source_tree`
  - `meizel.api.tracked_files`
  - `meizel.api.GitRepo`
  - `meizel.api.MeizelError`
  - `meizel.api.roles_at`, `meizel.api.parse_roles`, `meizel.api.select_packages`, `meizel.api.framework_dirs`
  - `meizel.api.pytest_test_hosts`
  - `meizel.api.object_of`, `meizel.api.is_mapping`, `meizel.api.is_object_list`
  - `meizel.api.Fact`, `meizel.api.FactKind` (replaced by `ImportFact` in `scripts/rules/contracts.py`)
- Replaced by `meizel` CLI JSON output:
  - `meizel.api.lanes_at` -> `python -m meizel --repo <root> tests --lane {static,native} --json`

## Remaining Phase 3b Contract Checklist (13 Symbols, 1 File)

All 13 remaining `meizel.api` symbols are confined to
`scripts/rules/meizel_adapter.py` to stay compatible with the currently pinned
`meizel` revision (`dff67a8b3253258eccb0707b83e4b3d5c7597d4b`) without changing
any lint's enforcement semantics:

1. **Policy parsing (`meizel.api.allowances`)** — used by `parse_policy` and
   `load_policy_allowances` to validate `meizel.policy.toml` (`[sections]` plus
   host rule tables).
   - Phase 3b option: expose a CLI JSON command (e.g. `meizel policy show --json`)
     or retain the lightweight TOML policy parser in `meizel`'s public surface.
2. **Structure budgets (`meizel.api.limits`, `meizel.api.tracked_children`)** —
   used by `scripts/lint/code_structure.py` (`budget_files`, `check_budgets`) and
   `scripts/lint/tests/test_budget_gate.py`.
   - Phase 3b option: expose `meizel budgets check --json` (returning violations,
     warnings, and tracked-directory counts) or move the budget rules wholly into
     `meizel check`.
3. **Python import facts and `TYPE_CHECKING` rule (`MeizelError`, `Sources`,
   `Universe`, `load_manifests`, `load_policy`, `load_universe`, `scan_tree`,
   `type_checking_in_scope`, `type_checking_lines`, `type_checking_violations`)**
   — wrapped behind `TypeScanContext` / `load_type_scan_context` for
   `scripts/lint/code_structure.py` and `scripts/rules/owners/runtime_boundaries.py`.
   - Phase 3b gap: `meizel` CLI does not yet emit resolved Python import facts
     (`src`, `dst`, `line`, `names`) as JSON for host-owned boundary rules, and
     `code_structure.py` still asserts `TYPE_CHECKING` diagnostics directly
     (`scripts/lint/tests/test_lints_cover_framework_dirs.py`).
   - Phase 3b target: add a CLI JSON export of resolved import facts (e.g.
     `meizel facts --lang python --json`) and retire duplicate `TYPE_CHECKING`
     scanning in `code_structure.py` once `meizel check` owns it everywhere.

Note: `base/log/tests/test_lint_sink_placement.py` still imports
`lint_common`, `roles_at`, `select_packages`, and `source_tree` from
`meizel.api`; migrate it in a follow-up PR scoped to `base/`.

Parent: [structure-tools](structure-tools.md).
