# Base — infrastructure utilities

- **Infrastructure utilities** (`base/db/__init__.py`, `base/agents/inbox/chat_delivery.py`, `base/pg_*.py`): Postgres/Redis client wrappers (pooled Postgres sessions manage application name and statement schedules via [process database gate](../db/docs/code-version-gate.md)); `base/agents/inbox/chat_delivery.py` owns the transaction-level client message identity (unique key + immutable body/agent/source comparison + stable inbound receipt), closing the commit/HTTP-response crash gap that a response cache cannot. Runtime events are OTLP log records emitted through `base.telemetry.emit` ([event contract](../telemetry/events/docs/events.md)); there is no separate live-event bus.

Parent: [base library](base.md).
