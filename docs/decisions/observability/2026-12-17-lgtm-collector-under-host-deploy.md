# LGTM and otel-collector are host_deploy sidecars; alerts have no built-in receiver

Decision (2026-12-17):

- `lgtm-{loki,tempo,prometheus,grafana}` and `otel-collector` are `host_deploy` sidecars under
  `io.meiva.host.<node>.sidecar.<kind>`, launched through `services.entrypoints.binary_exec`
  (vendored native binaries have no Python module). Binaries, configs and data stay where
  converge puts them; cutover only moves the launchd unit, so data directories are reused in place.
- The fleet config's `services.lgtm_host` names the single LGTM station. A host that runs LGTM
  units while not being that host is refused (`blocked`), never adopted. Every host gets one
  collector.
- The memory sidecars are placed by `services.memory` (search host, indexer host, embeddinggemma
  host and its server parameters); their launch arguments are derived from it, so there is no
  second source of defaults.
- Alerts: there is no gateway, and `/api/alerts` has no implementation on main. Rejected: keeping
  the loopback `:8000` fallback (Grafana would deliver into the void and report success-shaped
  failures nowhere). Chosen for now: an unset `MEIVA_ALERTS_WEBHOOK_URL` renders an explicit
  not-configured target (loopback discard port), so each delivery fails visibly on the
  `meiva-alerts-webhook` contact point. Open: a real receiver (an agent_host alert entry on the
  LGTM node that turns Grafana's webhook payload into a message to a named agent) needs a choice
  of target agent.
