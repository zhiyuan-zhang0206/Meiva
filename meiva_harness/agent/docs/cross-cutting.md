# Cross-Cutting Concerns

Meiva's **cross-cutting concerns**—shared mechanisms that span all subsystems. These are not independent "modules", but foundational capabilities that permeate every domain like agent-runtime, infra, etc.

## Sub-concepts

- **Logging** — Structured logging system: the process's local log file, structured events as log lines (`base.telemetry.emit`), node_enter/node_exit lifecycle events
- **Sessions** — session lifecycle: naming conventions, environment variable forwarding, records + logs
- **Environment Variables** — Key environment variables and their propagation chain: MEIVA_AGENT_ID, MEIVA_HOME, etc.
- **Process Lifecycle** — Process lifecycle management: spawn → running → terminate → resurrect
