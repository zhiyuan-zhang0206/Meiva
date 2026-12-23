# Base library dependencies

The base-layer domain map below complements the public
[entry points](entry-points.md).

- [Language Model Provider Layer](../../../meiva_harness/docs/lm/lm/lm.md) — LLM provider abstraction layer, used by meiva_harness/agent/graph/llm/node.py via factory to build chat models
- [Agent Cross-Process Contract](agents-contract.md) — agent ↔ Host state/exception/wire protocol contract
- [Message Metadata Contract](../../../base/agents/messages/docs/kwargs.md) — typed `meiva_*` metadata inside a message's `additional_kwargs`
- [Logging](../../../base/log/docs/log.md) — structured logging to the process's local log file
- [Telemetry primitives](../../../base/telemetry/README.md) — `emit()`, a structured event as one log line, and the process clock usage is stamped with
- [Database Layer](../../../base/db/docs/db.md) — SQLite schemas
- [Machine Identity](../../../base/cluster/docs/machine.md) — the machine name
- [`$MEIVA_HOME` Layout](../../../base/paths/docs/paths.md) — `$MEIVA_HOME` layout
