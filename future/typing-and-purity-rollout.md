# Typing and purity rollout

[Code placement and purity](../docs/conventions/architecture/code-placement-and-purity.md) owns the rules, and
[`meizel`](https://github.com/zhiyuan-zhang0206/meizel) checks them. The checker is its own repository, pinned in
`pyproject.toml`; its design and a port to another language are planned there. This file is what is left to do in this
repository.

- **`reportAny` and `reportExplicitAny` as errors everywhere.** They are warnings by default and errors in the
  directories that `pyproject.toml` lists. A directory joins the list when its count reaches zero. When the last one
  has joined, the two rules become global errors and the list goes. The `reportUnknown*` rules are already there.
- **`purity = "strict"` for the modules that already qualify**, and `"ratchet"` for the ones that nearly do. The count
  of recorded debt is `.venv/bin/python -m meizel debt`; each entry names its owner and exit condition.
- **The frontend.** Nothing checks `ui/web/src` for the same boundaries: import doors, module mocks, and pure state
  reducers that stay pure. It needs a TypeScript scanner in `meizel` first.
