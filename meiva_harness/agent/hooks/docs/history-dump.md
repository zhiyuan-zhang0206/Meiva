# History Dump — Pre-Compact JSONL Dump of the Conversation

## Responsibility

`meiva_harness/agent/hooks/history_dump.py:dump_history()` — pre-compact JSONL dump of the full conversation, written by both compaction paths (`meiva_harness/agent/graph/claim/_decide.py` and `meiva_harness/agent/graph/hooks/compact.py`) before the history is wiped. It takes the agent's workspace directory and the write moment as values (`dump_history(messages, workspace, config, *, now)`); the file name is `meiva_harness/agent/hooks/dump_name.py:dump_filename`, a `strict` function of the messages and `now`, so a test hands in `tmp_path` and a fixed instant instead of replacing `workspace_dir` or the clock.

The hook layer around it is [Agent Hooks](hooks.md)'s to state.

## Entry Points

- `meiva_harness/agent/hooks/history_dump.py` — `dump_history`, the dump writer
- `meiva_harness/agent/hooks/dump_name.py` — `dump_filename`, the pure file name

Parent: [Agent Hooks](hooks.md).
