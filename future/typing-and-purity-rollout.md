# Typing and purity rollout

[Code placement and purity](../docs/conventions/architecture/code-placement-and-purity.md) owns the rules, and
[`meizel`](https://github.com/zhiyuan-zhang0206/meizel) checks them. The checker is its own repository, pinned in
`pyproject.toml`; its design and a port to another language are planned there. This file is what is left to do in this
repository.

- **`reportAny` and `reportExplicitAny` as errors everywhere.** Complete for every included top-level tree (`base`,
  `meiva_meta_harness`, `meiva_harness`, `meiva_builtins`, `scripts`, `packaging`, `tests`, plus
  `tests/components/meiva/sdk/tests`) and every subdirectory of `meiva/` (11 subdirectories).
  `scripts/codegen/pyright_tests_owing_any.txt` is empty (0 prefixes; all 62 generated test opt-out blocks are gone).
  Only the top-level files of `meiva/` stay at `"warning"` because pyright `executionEnvironments` match directories
  rather than single files and `meiva/__init__.py` holds intentional `Any` on its dynamic module slots (`state`,
  `state_update`). Retiring the
  remaining `gen_pyright_test_environments.py` helper and its hook/docs waits until `meiva/__init__.py` can drop `Any`
  or gets removed in a dedicated cleanup. The `reportUnknown*` rules are already global errors.
- **`purity = "strict"` for the modules that already qualify**, and `"ratchet"` for the ones that nearly do. In `meiva/`,
  in `meiva_harness/` and in `base/` outside `base/api_contracts/host/`, the modules that qualify are declared; most of
  the rest perform an effect or depend on a module that does, so each needs its effect moved out first. In
  `meiva_harness/` the two dependencies that hold back the most modules are `base.log` and `meiva.support.context`.
  `meiva_builtins/`, `scripts/` and most of `meiva_meta_harness/` are swept too. Of the modules there that do not
  qualify, about nine in ten break a rule in their own code, most often a filesystem call, an `async def` or `sqlite3`,
  so making a shared dependency pure would free few of them. `packaging/` holds one build hook, which reads files and
  runs Git, so it has nothing to declare. Not swept, because other work is changing them: in `meiva_meta_harness/`,
  `desktop/`, `host/permissions_helper/`, `host_root/rust_supervisor/`, `agent_host/invocation/composer/`,
  `entrypoints/` and the files directly in `fleet/`.
  `meizel` does not see every effect, so read a module before declaring it. Three pass the check and stay undeclared:
  `agent_host/lifecycle/fatal.py` writes to stderr, `scripts/ci/collection_tracebacks.py` starts a thread that writes a
  file, and `host/env/registry.py` returns the live `os.environ`.
  The count of recorded debt is `.venv/bin/python -m meizel debt`; each entry names its owner and exit condition.
- **The frontend.** Nothing checks `ui/web/src` for the same boundaries: import doors, module mocks, and pure state
  reducers that stay pure. It needs a TypeScript scanner in `meizel` first.
