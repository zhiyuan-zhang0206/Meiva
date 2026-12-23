# Observability is local log files; the central telemetry stack is deleted

Decision (2026-12-18, the user's choice): each host writes its own log under its own home, and
nothing collects, ships or stores telemetry centrally. The LGTM stack (Loki, Grafana, Tempo,
Prometheus), the otel-collector, the OTLP export and the event, metrics and trace pipeline are
deleted. Meiva is a small single-user setup: mechanisms come first.

## Context

The stack cost far more than it was used:

- **No consumer.** Grafana had no real use, no production code read Loki, Tempo or Prometheus,
  and agent turns did not query them to answer questions.
- **No working alert.** The alert rules fired and delivered nothing. A contact point with an empty
  URL crash-loops Grafana, and nothing notices. Incidents are found by the user and by surveys,
  not by alerts.
- **Partial coverage.** Host OTLP events did not arrive from every host, and the one host event
  that mattered, `agent_host.turn`, copied fields that `host_turns` and `host_turn_timing`
  already hold in SQLite.
- **Cost.** It used substantial memory and disk, and most log lines were Grafana logging about
  itself and httpx request lines.
- **Logs that misled.** The host logged through `logging.basicConfig` to launchd's stderr file:
  no timestamp, no PID, never rotated. A staging home could also write into the production
  file, so a search of it produced false counts.

The facts the operator needs live in SQLite at their owner: `agent.db` and `host.db` on each
host. Reading them takes a few seconds per host. The peer fan-out routes (`status-peer`,
`balances-peer`, the operator roster and timeline) already reach them across hosts.

## Decision

- **Local logs.** The host writes `<host home>/logs/host.jsonl`, where the host home is its
  `--home`. Each record is one flat JSON object carrying `ts` (UTC, milliseconds), `pid`,
  `boot_id`, `home`, `release`, `level`, `logger` and `msg`, and also `agent`, `inbox_id` and
  `exc` when present. Files rotate at 20 MB; ten rotated files are kept, none older than 14 days.
  Once this file is open, the host writes nothing else to stderr. launchd's stderr file is left
  for crash output, and the host rotates it at start when it is over 10 MB. httpx and httpcore log
  at WARNING in every process.
- **Deleted.** The LGTM and otel-collector units and their host_deploy kinds, `deploy/lgtm`
  (including the alert rules) and `deploy/otel-collector`. The observability CLI except
  `meiva logs`, the lgtm/otel toolchain health checks, `metaharness_observability.py` and the
  inspect-a-trace skill.
- **Deleted.** The OTLP export, `base/telemetry` events, metrics and delivery, tracing and its W3C
  trace-context propagation, `host_telemetry`, `audit_events` and its lint, and the event-registry
  codegen. `emit()` keeps its call shape and writes one line to the process's local log. The
  computer-use audit table and the usage and cost ledger stay.
- **Reading logs.** An operator or agent reads the owner host's file. Remotely, that means SSH to
  the host.
- **No alert pipeline, no out-of-band channel.** The user declined a non-LLM channel. A message
  that appears in the sidebar is the only notification path any future check may use.

## Alternatives rejected

- **Keep OTel and LGTM, moved under host_deploy** (the
  [2026-12-17 choice](2026-12-17-lgtm-collector-under-host-deploy.md)). This needs a collector on
  every host, a new SLI exporter that would only copy SQLite, alert receivers and a watchdog for
  Grafana, and it adds no answer the owner databases do not already give.
- **A slim TSDB** (VictoriaMetrics with vmalert). This brings back a store, a receiver and that
  store's own dead-man for trend charts. Nobody has asked for charts.
- **A hosted backend** (Grafana Cloud). Agent logs carry user content and would leave the
  machines, and collectors are still needed on every host.
- **The full C1 plan of 2026-12-18.** It added SLIs S1 to S5 computed by each host, a
  `/host-local/health` peer fan-out, a `builtin:health-check` NodeSchedule alerting the on-call
  agent through the outbox, peer dead-man checks and a `meiva logs` fan-out. All of it was
  deferred the same day: mechanisms first.
- **OTLP-JSON log lines** (the OTel Logs Data Model, as the stock collector's file receiver
  reads them). The flat format is already in place and is enough.

## Consequences

- There is no trace waterfall, no cross-host log query and no metric history. Reading the recent
  logs of a host that is down, or whose disk was wiped, needs SSH or has to wait until the host
  is back.
- Central telemetry can return later as configuration, not code: a stock otel-collector whose
  filelog receiver, with a JSON parser, tails `host.jsonl`.
- The repository deletion stops nothing that is already running. Booting out the LGTM and
  collector units that are still running, and deleting their data
  directories, is operator work.
- These still need cleanup:
  - `base/config` still declares observability and OTLP settings that nothing reads.
  - The OpenTelemetry and traceloop dependencies are still locked. One deploy module still imports
    OpenTelemetry.
  - The harness CLIs still set their own OTel environment.
  - host_deploy still passes `--otlp-endpoint` to the desktop sidecars, which ignore it.
    (Resolved: the desktop sidecar flag is retired and refused; no sender remains.)
- The records under `observability/telemetry/` and `observability/events/` describe the deleted
  pipeline. They stay as history.
