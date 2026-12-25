# `meizel` Adapter and Phase 3b Completion

`scripts/rules/meizel_adapter.py` is the single adapter boundary between
`scripts/` (plus `tests/ci/`) and the `meizel` CLI (pinned to `v0.16.0`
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
     `meizel facts --lang python --include-untracked --json [targets...]`
     wrapped behind `TypeScanContext` / `load_type_scan_context`.

`scripts/rules/meizel.toml` declares `meizel_adapter.py` under `[roots]` with
`kinds = ["environ", "pid", "random"]` because it is the single CLI boundary
invoking `meizel-rs` (or `sys.executable -m meizel`) and staging ephemeral
policy / changed-file inputs with `tempfile`.

`meizel v0.16.0` added `--include-untracked` to `meizel facts --lang python`,
so `scripts/rules/untracked_scan.py` (the temporary stdlib AST fallback used
under `v0.15.0`) has been deleted. `load_type_scan_context` passes
`--include-untracked` unconditionally so non-ignored untracked working-tree
`.py` files are analyzed by the same Rust engine as tracked files (while
gitignored untracked files stay excluded and `git add -f` tracked files stay
included). `TypeScanContext.scan` fails loudly with `StructureToolError` if
asked for a path not present in the `meizel facts` result.

## `meizel check` Speed (`v0.15.0` -> `v0.16.0`, same worktree)

| Command | Median (ms) | Notes |
| --- | ---: | --- |
| `v0.14.0` `python -m meizel check` | `1674.4` | historical baseline `[1058.5, 1674.4, 2131.2]` |
| `v0.15.0` `meizel-rs --no-cache check` | `253.3` | same worktree `[1198.9, 253.3, 249.8]` (first run cold OS page cache) |
| `v0.15.0` `meizel-rs check` (warm) | `336.2` | same worktree `[330.9, 338.7, 336.2]` |
| `v0.16.0` `meizel-rs check` (cold empty cache) | `1060.4` | populates sharded cache |
| `v0.16.0` `meizel-rs --no-cache check` | `228.0` | same worktree `[221.2, 229.3, 228.0]` |
| `v0.16.0` `meizel-rs check` (1-file edit incremental) | `176.0` | same worktree `[176.0, 175.8, 177.0]`; revert `178.4` |
| `v0.16.0` `meizel-rs check` (0-file warm) | `27.3` | same worktree `[29.0, 27.6, 27.3, 27.1, 27.3]` (`12.3x` vs `v0.15.0` warm) |
| `v0.16.0` `python -m meizel check` (warm) | `109.7` | same worktree `[112.5, 109.5, 109.7]` (includes Python startup) |

Warm `v0.16.0` `meizel-rs` subcommand medians on this checkout:
`policy show --json` `15.4 ms`, `budgets check --json` `73.6 ms`,
`facts --lang python --json` (cached) `51.7 ms`,
`facts --lang python --include-untracked --json` (uncached) `207.8 ms`.

Parent: [structure-tools](structure-tools.md).
