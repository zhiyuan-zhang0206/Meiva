# Base library dependencies

The base-layer domain map below complements the public
[entry points](entry-points.md).

- [Language Model Provider Layer](../lm/docs/lm/lm.md) — LLM provider abstraction layer, used by agent/graph/llm/node.py via factory to build chat models
- [Agent Cross-Process Contract](agents-contract.md) — agent ↔ gateway state/exception/wire protocol contract
- [Message Metadata Contract](../agents/messages/docs/kwargs.md) — typed `meiva_*` metadata inside a message's `additional_kwargs`
- [Logging](../log/docs/log.md) — structured logging to the process's local log file
- [Telemetry primitives](../telemetry/README.md) — `emit()`, a structured event as one log line, and the process clock usage is stamped with
- [Database Layer](../db/docs/db.md) — base/db/__init__.py provides database connection pool, depended on by services and gateway
- [Machine Identity & Capabilities](../cluster/machine/docs/machine.md) — machine name + capability set, `machines` table, spawn-target invariant
- Schema Migrations (baseline + deltas) — baseline + delta schema model, applied set, version assertion
- [`$MEIVA_HOME` Layout](../paths/docs/paths.md) — `$MEIVA_HOME` layout
