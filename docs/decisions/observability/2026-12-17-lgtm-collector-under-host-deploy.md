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

## Inert until configured

Without a `services` block in the fleet config, `cutover_bootstrap` neither discovers, retires,
re-renders nor adds any LGTM or collector unit; the plan is the one it was before this change.

## Placement to enable later (not a default; enable only after the cluster-token deploy)

LGTM stays on macbook-air (data reused in place). The three memory sidecars all run on macmini:
its vault is the fullest (69M against 32M on macbook-air), legacy-agents live there, and it is
always on while macbook-air is a laptop.

```json
"services": {
  "lgtm_host": "macbook-air",
  "memory": {
    "search_host": "macmini",
    "indexer_host": "macmini",
    "embeddinggemma": {
      "host": "macmini", "address": "127.0.0.1", "model_path": "<path>", "revision": "<64-hex sha256>",
      "cache_dir": "<path>", "device": "<device>", "max_input_length": 512, "bind_host": "127.0.0.1"
    }
  }
}
```

Partly superseded by: [alerts/2026-12-18-grafana-alerts-have-no-receiver.md](alerts/2026-12-18-grafana-alerts-have-no-receiver.md) — the Alerts bullet: the not-configured webhook target and `MEIVA_ALERTS_WEBHOOK_URL` are removed, and Grafana provisions no receiver.

Superseded by: [2026-12-18-local-logs-no-central-telemetry.md](2026-12-18-local-logs-no-central-telemetry.md) — the LGTM stack, the otel-collector and their host_deploy kinds are deleted; each host writes a local log file.
