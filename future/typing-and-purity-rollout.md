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
  `state_update`) and PEP 562 `__getattr__ -> Any` (`meiva/meizel.toml` `[debt.any-collaborator]`). Retiring the
  remaining `gen_pyright_test_environments.py` helper and its hook/docs waits until `meiva/__init__.py` can drop `Any`
  or gets removed in a dedicated cleanup. The `reportUnknown*` rules are already global errors.
- **`purity = "strict"` for the modules that already qualify**, and `"ratchet"` for the ones that nearly do. The count
  of recorded debt is `.venv/bin/python -m meizel debt`; each entry names its owner and exit condition.
- **The frontend.** Nothing checks `ui/web/src` for the same boundaries: import doors, module mocks, and pure state
  reducers that stay pure. It needs a TypeScript scanner in `meizel` first.
