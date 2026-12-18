# scripts/lint/ — Code and AST Safety Lints

Code-quality and Python-convention guards, mostly invoked by
`.pre-commit-config.yaml` and CI. Document / OKF / skill / migration-format
guards are a separate group: [scripts/content_lint/ — Document and Content Lints](../../content_lint/docs/content_lint.md).

## The linters

- `code_structure.py` — `main(argv, *, repo_root, baseline_base)` returns the gate exit code; Python file/CC/nesting budgets; ≤20 tracked entries in every non-root directory, including docs, tests, hidden files and links; locality (doors, owners, no path imports; `python-conventions.md`); [ambient state](../../rules/docs/ambient-state.md). Ambient-state maps are shrink-only; budgets and locality have no exemptions. Diagnostics explain cohesive refactoring options; hard violations fail the run, and a file the change touches within ten lines of the file ceiling also prints one `meizel: warning:` line that does not — the paths that line considers are those the comparison commit saw the change touch, so a full-repository run stays quiet about files nobody edited.
- `no_os_environ.py` — Python conventions. Sibling-import guard: [`meizel/language/`](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/language).
- Ruff S110 checks lone-pass handlers in production code, including typed exceptions.
- `meiva_root_scope.py` — the `services/supervision/meiva_root` boot program stays a separate codebase (ruling 2026-09-12): no permission-domain symbol may leak into its scope; `# meiva-root-scope-ok: <reason>` opts a line out.
- `no_terminated_writes.py` — rejects literal assignments and positional binds that write the historical `terminated` status to `agents_meta`.
- Clock-lattice vocabulary lint: now [`scripts/rules/owners/clock_lattice.py`](../../rules/owners/clock_lattice.py) (topology: `base/deploy/timing.py`).
- `time_bomb.py` — tests may not exactly assert a value derived from a repo fixed-instant constant when the derivation can reach the real clock; pin the clock, use a tolerance, or opt out with `# time-bomb-ok:`. Source half threads a clock parameter into fixed-instant window boundaries; fixture half catches a fixed calendar literal bound to a window-shaped name. Public `main(argv, *, repo_root=None)` takes the argument list as a required parameter (the `__main__` guard of `time_bomb.py` reads `sys.argv[1:]` once and passes it in) and accepts an explicit repo.
- `agent_docstrings.py` — agent-visible docstring guard (the `_KNOWN_DIRTY_FILES` allowlist lives in the script's header and the "SDK docstring discipline" section of `AGENTS.md`).
- `turn_scoped_config.py` — per-agent settings come from the agent's slices (`base/host/env/agent_slices.py`), not `settings`, `get_field` or a bare `resolve_setting`.
- `config_plane.py` — readers of the retired configuration plane (an import of `base.config`, a `<Name>Settings.from_environment` call, a call that boots a home's `.env`, an import of python-dotenv) may only shrink. The count ratchet below freezes them in `scripts/lint/baseline/config_plane.json` and pins each site: no kind's total or recorded path's count may rise. A process takes each value from its owner instead: a launch spec from its launcher or a host SDK socket query ([decision](../../../docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md)).
- `ratchets/count_ratchet.py` — the count ratchet that `config_plane.py` and `ratchets/vocabulary.py` share: a lint's counts are frozen as `kind -> path -> count` in a JSON baseline under `scripts/lint/baseline/`; the tree must match it exactly (`--write-baseline` records a shrink), and no kind's total may rise against the comparison commit (`LINT_STRUCTURE_BASELINE_BASE`, else the merge base with `origin/main`). A ratchet that pins sites also refuses a rise in any recorded path's count. A kind the comparison commit does not record yet is frozen at its first count.
- `ratchets/vocabulary.py` — retired names for a cluster host (`local_node`, `host_node`, `machine_name`, ...) and for the meiva harness (`native_turn`, ...) may only shrink in non-test Python; a term matches in every case style and separator. Its baseline is `scripts/lint/baseline/vocabulary.json`; a use may move between files while its term's total stays the same ([cluster vocabulary](../../../docs/conventions/architecture/vocabulary.md)).
- `fixture_scope.py` — a pytest fixture may not mutate a process global at a scope that outlives its blast radius: (1) `scope="session"` outside `tests/fixtures/provisioning.py` plus any write to `os.environ` / a `settings` field / a module global; (2) `scope="package"` in a directory with no `__init__.py`, where pytest silently falls back to session scope. `tests/fixtures/provisioning.py` is the only exemption.
- `host_platform_marks.py` — a test may not read the process's own platform (`sys.platform`, `Host.system()`, `Platform.current()`) or resolve through the ambient PATH (`shutil.which` without `path=`) unless it says so: inject a fake `Host`, or declare a subject that only exists on one host with `@pytest.mark.requires_host(...)`. `# host-ok: <reason>` exempts what the rule cannot judge; the frozen baseline only shrinks. See [host-platform-marks](host-platform-marks/host-platform-marks.md); it also refuses a platform *written down* where the process's is meant (a launch receipt's platform comes from `Platform.current()`, see [the platform written down](host-platform-marks/written-platform.md)).
- `python_lock.py` — wraps `base/toolchain/python_lock.py`: `uv.lock` needs PyPI registry and `files.pythonhosted.org` URLs; mirrors stay local. Pre-commit + `repo-language` CI; no project deps.
- `zombie_pyright_ignores.py` — a `# pyright: ignore[...]` whose named rule pyright no longer reports at that line is dead weight; `--check`/fix modes.

## `async_no_sync_blocking.py`

[Async-no-sync-blocking lint](async-no-sync-blocking.md).

## `logger_add_diagnose.py`

Two rules over `logger.add(...)`: the call lives in `base/log/`, and it passes a
literal `diagnose=False`. Moved out of this node once they stopped fitting on
one topic — [logger add diagnose](logger-add-diagnose.md).

Wired into pre-commit (`lint-logger-add-diagnose`); rationale in the script docstring.

## CLI contract (explicit targets)

The `lint_*.py` gates that take path arguments share one contract: a typo'd target never scans silently, and an out-of-repo target scans rather than crashes.

- **No arguments** — scan the default scope (`_SCAN_DIRS`, the git-tracked file list, ...).
- **Explicit arguments must resolve.** A missing one is `error: target path(s) not found: <argument(s)>` on stderr, exit 1. Resolution is per-script: absolute paths as-is; a relative path against the repo root with a caller-cwd fallback (`lint_no_cjk` / `lint_no_tailnet`), against the repo root only (`time_bomb`), or against the caller's cwd (the rest; pre-commit passes absolute paths).
- **Out-of-repo targets scan under their absolute path.** Scope-anchored scripts (`code_structure` / `fixture_scope`) skip out-of-scope targets (rc 0). Directory targets enumerate members (`turn_scoped_config` takes `.py` files only, so a directory scans nothing); an unreadable member (dangling symlink, non-UTF-8) is skipped. `time_bomb` resolves callees through its repo-scoped index, so an out-of-repo source file's source half silently passes; only its test half applies.

## `no_silent_failures.py`

[No-silent-failures lint](no-silent-failures.md).

## `loguru_format.py`

Message-format and lost-traceback rules for loguru vs stdlib loggers — see
[Loguru format lint](loguru-format.md).

Parent: [scripts](../../docs/scripts.md).
