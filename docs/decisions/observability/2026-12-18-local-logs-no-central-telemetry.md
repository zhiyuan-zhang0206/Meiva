# Observability is local log files; the central telemetry stack is deleted

Decision (2026-12-18, the user's choice): each host writes its own log under its own home, and
nothing collects, ships or stores telemetry centrally. The LGTM stack (Loki, Grafana, Tempo,
Prometheus), the otel-collector, the OTLP export and the event, metrics and trace pipeline are
deleted. Meiva is one person's setup on four Macs: mechanisms come first.

## Context

A read-only survey of all four hosts on 2026-12-18 measured the stack against its use:

- **No consumer.** Grafana had no query history, no session and no token. No production code read
  Loki, Tempo or Prometheus. Of 25,996 `agent.db` files, no agent turn queried them to answer a
  question. The only real queries in 30 days of harness transcripts were one 2026-11-11 query
  about a retired plugin, and the survey itself.
- **No working alert.** 85 rules produced 240 alerting transitions and 0 deliveries. Grafana
  crash-looped from 2026-12-14 23:55 to 2026-12-18 10:09 (about 82 h, about 28,000 restarts) on
  an empty contact-point URL, and nobody noticed. None of the week's roughly 17 incidents was found
  by an alert: about 11 were found by the user and 6 by surveys.
- **Partial coverage.** Host OTLP events came from 2 of 4 hosts, and company-air had no collector.
  The one host event that mattered, `agent_host.turn`, copied fields that `host_turns` and
  `host_turn_timing` already hold in SQLite.
- **Cost.** About 1.84 GB RSS and 2.8 GB of disk on one laptop. 1.95 M log lines a day, of which
  74% was Grafana logging about itself and 24% was httpx request lines.
- **Logs that misled.** The host logged through `logging.basicConfig` to launchd's stderr file:
  no timestamp, no PID, never rotated (23 MB on company-air). A cutover staging home also wrote
  into the production file. Grepping it produced a false "128 restarts in 32 h".

The facts the operator needs live in SQLite at their owner: `agent.db` and `host.db` on each
host. Reading them took 0.9 to 3.4 s per host. The peer fan-out routes (`status-peer`,
`balances-peer`, the operator roster and timeline) already reach them across hosts.

## Decision

- **Local logs.** The host writes `<host home>/logs/host.jsonl`, where the host home is its
  `--home`. Each record is one flat JSON object carrying `ts` (UTC, milliseconds), `pid`,
  `boot_id`, `home`, `release`, `level`, `logger` and `msg`, and also `agent`, `inbox_id` and
  `exc` when present. Files rotate at 20 MB; ten rotated files are kept, none older than 14 days.
  Once this file is open, the host writes nothing else to stderr. launchd's stderr file is left
  for crash output, and the host rotates it at start when it is over 10 MB. httpx and httpcore log
  at WARNING in every process. (#10145)
- **Deleted.** The LGTM and otel-collector units and their host_deploy kinds, `deploy/lgtm`
  (including the alert rules) and `deploy/otel-collector`. The observability CLI except
  `meiva logs`, the lgtm/otel toolchain health checks, `metaharness_observability.py` and the
  inspect-a-trace skill. (#10168)
- **Deleted.** The OTLP export, `base/telemetry` events, metrics and delivery, tracing and its W3C
  trace-context propagation, `host_telemetry`, `audit_events` and its lint, and the event-registry
  codegen. `emit()` keeps its call shape and writes one line to the process's local log. The
  computer-use audit table and the usage and cost ledger stay. (#10176)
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
  reads them). This was requested after the flat format had already landed. The rule was to keep
  OTLP-JSON only if it was already done, so the flat format stays.

## Consequences

- There is no trace waterfall, no cross-host log query and no metric history. Reading the recent
  logs of a host that is down, or whose disk was wiped, needs SSH or has to wait until the host
  is back.
- Central telemetry can return later as configuration, not code: a stock otel-collector whose
  filelog receiver, with a JSON parser, tails `host.jsonl`.
- Two recorders landed before the scope was cut, and they stay as facts with no reader yet:
  `host_lifecycle` in `host.db` (#10144: starts, heartbeats and stops with a reason) and turn and
  outbox stage times in `agent.db` (#10146: `first_output_at`, `last_output_at`, `enqueued_at`,
  `delivered_at`).
- The repository deletion stops nothing that is already running. Booting out the LGTM and
  collector units still running on macmini, company-mini and macbook-air, and deleting their data
  directories, is operator work. The labels are listed in #10168.
- These still need cleanup:
  - `base/config` still declares observability and OTLP settings that nothing reads.
  - The OpenTelemetry and traceloop dependencies are still locked. One deploy module still imports
    OpenTelemetry.
  - The harness CLIs still set their own OTel environment.
  - host_deploy still passes `--otlp-endpoint` to the desktop sidecars, which ignore it.
- The records under `observability/telemetry/` and `observability/events/` describe the deleted
  pipeline. They stay as history.
