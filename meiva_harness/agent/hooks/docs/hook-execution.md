# Hook Execution — Ordering and Co-Write Arbitration

## Responsibility

The hook container nodes run a fixed sequence of `Hook` instances at each edge
and merge what they return. This node records the sequence and the merge rule;
the `Hook` base class, declaration and hook points are
[Agent Hooks](hooks.md)'s to state.

## Execution order

- **Hook execution**: `meiva_harness/agent/graph/hooks/framework.py:hooks_at` composes the `(feature | None, hook)` sequence. At `before_llm`, repair runs first, then features in their existing order, then the remaining framework hooks; at other edges, features precede framework hooks. `make_hook_runner(name, default_next, hooks)` fixes that sequence for the graph's lifetime; `meiva_harness/agent/graph/hooks/node.py:hook_node` wraps it in lifecycle events. Every hook receives the same original `(state, runtime, config)`, and only returned deltas merge in execution order. Repair therefore cannot wipe an earlier feature note while retaining its state update. There is no priority system or intermediate state mutation.

## Co-write arbitration

- **Co-write arbitration**: If two hooks within the same run write to the same state key—if that key has a non-trivial reducer in the state schema (e.g. the `messages` channel's guarded reducer), the runner merges both values using the reducer; if no reducer, raises `RuntimeError` fail-loud (refusing silent last-wins, preventing one hook's wholesale replacement from swallowing another hook's appended content)

## Entry Points

- `meiva_harness/agent/graph/hooks/framework.py:hooks_at()` — composes feature and framework hooks for graph build
- `meiva_harness/agent/hooks/_registry.py:make_hook_runner()` — the hook loop; `meiva_harness/agent/graph/hooks/node.py:hook_node()` wraps it at graph build time

Parent: [Agent Hooks](hooks.md).
