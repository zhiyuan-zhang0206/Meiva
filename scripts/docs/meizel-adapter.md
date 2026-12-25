# `meizel` Adapter and Phase 3b Completion

`scripts/rules/meizel_adapter.py` is the single adapter boundary between
`scripts/` (plus `tests/ci/`) and the `meizel` CLI (pinned to `v0.15.0`
prebuilt Rust wheels bundling `meizel-rs`). Pure stdlib contracts consumed by
`strict` rule modules live beside it in `scripts/rules/contracts.py` with zero
`meizel` imports and zero I/O.

Why it lives under `scripts/rules/` instead of `scripts/structure/`:
`scripts/meizel.toml` already declares `"structure" = ["rules"]`, so placing
the adapter in `scripts/rules/` keeps the package graph acyclic, reuses a
directory already covered by `[lint] tooling` in `meizel.policy.toml` and CI's
lint-tooling path filters, and keeps `scripts/rules/` well below the 20-entry
directory cap.

## Before -> After (`origin/main` `010ba24362` -> `meizel v0.15.0` Phase 3b)

Measured by AST scan of `import meizel` / `from meizel...` across all tracked
`*.py` files:

| Scope | Files | Import entries | Unique symbols |
| --- | ---: | ---: | ---: |
| `scripts/` | `41 -> 0` | `132 -> 0` | `30 -> 0` |
| `tests/` | `2 -> 0` | `3 -> 0` | `3 -> 0` |
| **In-scope total (`scripts/` + `tests/`)** | **`43 -> 0`** | **`135 -> 0`** | **`31 -> 0`** |
| Whole-repo total (including `base/`) | `44 -> 0` | `139 -> 0` | `31 -> 0` |

`tests/fixtures/static_environment.py` invokes
`python -m meizel --repo <root> tests --lane <lane> --json`.
`scripts/hooks/meizel_run.py` calls `git` directly via `subprocess.run` and
imports nothing from `meizel` or `scripts.rules`.

## Eliminated Symbols (All 31)

- Phase 3a — replaced by pure stdlib/`git`/`tomllib` helpers in
  `scripts/rules/contracts.py` and `scripts/rules/meizel_adapter.py` (18):
  - `meizel.is_test_path`, `meizel.api.lint_common`
  - `meizel.api.SourceTree`, `meizel.api.source_tree`, `meizel.api.tracked_files`
  - `meizel.api.GitRepo`, `meizel.api.MeizelError`
  - `meizel.api.roles_at`, `meizel.api.parse_roles`, `meizel.api.select_packages`, `meizel.api.framework_dirs`
  - `meizel.api.pytest_test_hosts`
  - `meizel.api.object_of`, `meizel.api.is_mapping`, `meizel.api.is_object_list`
  - `meizel.api.Fact`, `meizel.api.FactKind` (replaced by `ImportFact` in `scripts/rules/contracts.py`)
  - `meizel.api.lanes_at` -> `python -m meizel --repo <root> tests --lane {static,native} --json`
- Phase 3b — replaced by `meizel v0.15.0` CLI JSON commands and stdlib helpers (13):
  1. **Policy parsing (`allowances`)** -> `python -m meizel --repo <root> policy show --json`
     (`parse_policy` stages in-memory policy text in a temporary directory and
     validates it through the same CLI command so no TOML policy validation
     logic is duplicated here).
  2. **Structure budgets (`limits`, `tracked_children`)** ->
     `python -m meizel --repo <root> budgets check [targets...] [--structure-dir dir]... [--changed-files file] --json`
     (`load_budgets` runs the CLI once per `code_structure.py` invocation;
     `tracked_children` is implemented in pure stdlib matching `meizel`'s
     NUL-terminated listing checks).
  3. **Python import facts and `TYPE_CHECKING` (`MeizelError`, `Sources`,
     `Universe`, `load_manifests`, `load_policy`, `load_universe`, `scan_tree`,
     `type_checking_in_scope`, `type_checking_lines`,
     `type_checking_violations`)** ->
     `python -m meizel --repo <root> facts --lang python --json [tracked_targets...]`
     wrapped behind `TypeScanContext` / `load_type_scan_context`.

`scripts/rules/meizel.toml` declares `meizel_adapter.py` under `[roots]` with
`kinds = ["environ", "pid", "random"]` because it is the single CLI boundary
invoking `sys.executable -m meizel` and staging ephemeral policy /
changed-file inputs with `tempfile`.

Note on untracked working-tree `.py` files: `meizel facts --lang python --json`
indexes git-tracked paths only. For untracked files admitted locally before
`git add`, `TypeScanContext.scan` runs a small stdlib AST fallback for
`if TYPE_CHECKING:` and direct `Import`/`ImportFrom` boundary checks until
`meizel facts` supports untracked inputs.

## `meizel check` Speed (`v0.14.0` -> `v0.15.0`, same worktree)

| Command | Median (ms) | Notes |
| --- | ---: | --- |
| `v0.14.0` `python -m meizel check` | `1674.4` | runs `[1058.5, 1674.4, 2131.2]` |
| `v0.15.0` `python -m meizel --no-cache check` | `1197.3` | runs `[1061.6, 1197.3, 1239.0]` |
| `v0.15.0` `python -m meizel check` (warm) | `403.1` | runs `[398.9, 403.1, 403.9]` (`4.2x` vs `v0.14.0`; includes Python startup) |
| `v0.15.0` `meizel-rs --no-cache check` | `1111.3` | runs `[987.7, 1111.3, 1412.1]` |
| `v0.15.0` `meizel-rs check` (warm) | `110.1` | runs `[96.3, 110.1, 222.0]` (`15.2x` vs `v0.14.0`) |

Warm `meizel-rs` subcommand medians on this checkout:
`policy show --json` `59.3 ms`, `budgets check --json` `197.9 ms`,
`facts --lang python --json` `237.4 ms`.

Parent: [structure-tools](structure-tools.md).
