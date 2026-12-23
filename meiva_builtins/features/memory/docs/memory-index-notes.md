# Memory index notes

An Agent starts every context window with two indexes in front of it, and only the indexes: each memory
is one file beside its index, read on demand. The Meta-Harness renders both for every harness
(`meiva_meta_harness/agent_host/invocation/composer/memory_notes.py`), as part of the
[standing context](../../../../meiva_meta_harness/docs/agents/harness/recall.md).

- **Shared index**: `MEMORY.md` at `meiva.memory.SHARED_PATH`. No note when
  `memory_index_inject_enabled` is off or the file is missing or empty.
- **Personal index**: `memory/MEMORY.md` in the Agent's workspace, created empty when missing.
  `memory_per_agent_inject_enabled` switches it. Over `memory_per_agent_index_max_lines` (0 disables the
  check) the index is still sent whole, with a reminder to trim it.

Each note names its index, its absolute folder and the SDK constant for it. The personal note also says
where `INHERIT.md` goes. Neither says how relative paths resolve: a claim about that can lead Agents
to write memory beside their working directory.

How to write notes is one of the working rules (`composer/guidelines.py`), not part of these notes. It is
switched by `prompt_memory_behavior_enabled` and left out when both indexes are off.

See also [Memory inheritance](memory-inheritance.md) and
[Text length budgets](../../../../meiva/support/packages/docs/text-budget.md).
