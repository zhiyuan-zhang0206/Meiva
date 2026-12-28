# scripts/rules/ — This Repository's Own Rules

## What is it

The rules here are this repository's, not the checker's. The scripts under `scripts/lint/` and
`scripts/structure/` run them, and `python -m meizel check` does not. Pure rule modules depend
only on `scripts/rules/contracts.py`; CLI shells and tests go through the single adapter in
`scripts/rules/meizel_adapter.py` (see [`scripts/docs/meizel-adapter.md`](../../docs/meizel-adapter.md)),
which isolates the remaining [meizel](https://github.com/zhiyuan-zhang0206/meizel) API calls.
They read their exemptions from tables in `meizel.policy.toml`, and the
`[sections]` table there declares the shape of each table (see the checker's policy document), so
`policy diff` reviews them the same way as the checker's own tables.

## Runtime boundaries

`owners/runtime_boundaries.py` judges meizel's resolved imports and, for the claim node, its AST. What
it can report in this tree:

- `meiva_harness/agent/runtime/control/` and `meiva_harness/agent/preparation/` import the Meiva
  Harness graph, its runtime, its state or its checkpoint.
- `meiva_harness/agent/graph/claim/` imports the transcript projection under `base/agents/history/`, or
  `meiva_harness/agent/llm/usage.py` instead of `meiva_harness/lm/usage`.

Its other checks name modules that no longer exist (`meiva_harness/agent/runtime/external/`,
`ReadTimelineSink`, `gateway/`), so they report nothing.

## Contents

- `owners/`: one owner per external capability. `decisions.py` holds Rule 5: each design
  decision has exactly one owning module, every other site is a bypass, and an exemption that
  goes stale fails. The owners and the exemptions are under `[single-owner]`. `clock_lattice.py`
  keeps lattice-vocabulary timing constants inside the clock-lattice family modules, or as
  aliases of a registered clock. It matches the vocabulary as whole words of a name, and a
  constant that holds text, a flag or `None` is not a clock. A name cannot say what its number
  counts, so a byte or token `BUDGET` is reported too: give it another name, or list it under
  `[clock-lattice.independent-clocks]` with the reason. An entry that silences nothing fails as
  stale. `timing_judgement.py` reports wall-clock comparisons in test
  assertions ([the timing judgement](timing-judgement.md)); its baseline is
  `meizel.timing_baseline.json` at the root.
- `state/`: dependency-injection rules.
  - `ambient_state/` is Rule 9: module-level state read to make a decision
    ([ambient state](ambient-state.md)).
  - `env_presence.py` judges an environment variable by its value, never by its presence:
    `"X" in os.environ`, `os.getenv("X") is None`, a `KeyError` handler around `os.environ["X"]`
    and a shell `[ -v X ]` or `[[ ! -v X ]]` all read an optional secret that is exported empty as configured. Its CLI
    (`env_presence_cli.py`) judges production Python, shell scripts and the workflow and action
    files, and its exemptions are under `[env-presence] files`.
    What it does not cover: `os.environ.get(NAME, default)` (and `os.getenv(NAME, default)`) keeps an
    empty value instead of the default, so it is the same mistake in a shape the rule cannot tell from
    a deliberate default; write `os.environ.get(NAME) or default`. In a shell, `${X-default}` and
    `${X+x}` test presence the same way; use `${X:-default}` and `${X:+x}`.

- `language/`:
  - `path_imports.py`: code under `meiva_builtins/` reaches other code through packages, never
    through a file path.
  - the PYTHONSAFEPATH sibling-import guard: `no_script_sibling_imports.py` is the shell, and
    `script_siblings.py` makes the decisions.

Each rule group keeps its tests in its own `tests/` directory.
