# Application service roster

An absent plugin `services.py` is optional. A present face with an import,
configuration, declaration or gate error reports and aborts roster evaluation;
it never produces a partial-success roster or enables a service by failing open.

`services.supervision.roster.composition.build_services()` owns the applicable service specifications. The
table below is a readable inventory of that registration. Native custody
and readiness belong to [Meiva Root](../../meiva_root/docs/meiva_root.md),
[host lifecycle](../../../../cli/commands/lifecycle/docs/lifecycle.md) and
[the service domain](../../../docs/services.md).

The package door exports the original `ServiceSpec` and standard-healthz builders
for plugins and declaration consumers. Full roster callers import
`services.supervision.roster.composition`; importing only a declaration does not
load application assembly or its service-specific observers. The builder objects,
service order and configuration-read timing remain unchanged.

Meiva Root builds and registers this roster once at startup. The memory-search
probe captures its URI and embedding provider with the roster's ports and URLs;
an existing roster keeps those values, and rebuilding it reads the current
process configuration. Configuration writes persist to `.env` and are adopted
when the consuming process restarts, as defined by
[runtime configuration](../../../../base/config/runtime_config.py). There is no
probe-specific hot-reload contract: mutating the supervisor's environment between
probe rounds no longer changes its memory-search target or provider.

<!-- lint:roster-table -->
| Service (suffix)         | Runs                                     | Healthcheck |
|--------------------------|------------------------------------------|-------------|
| `gate` (gateway only) | `.venv/bin/python -m services.entrypoints.gate.daemon` (root-owned public HTTP entry on `:3000`: auth-gates and proxies the Next.js `frontend`, and renders the login and Service unavailable pages) | `services.supervision.healthchecks.gate` (`GET /__meiva/healthz` identity-verified) |
| `agent-host` (agent-runner only) | `.venv/bin/python -m services.agent_runner.agent_host.daemon`: one host schedules local turns with bounded concurrency, shared workload/control pools and per-agent context. Idle has no task. `/stats` reports active turns and cache use. Normal update drains claim, checkpoint, continuation and execution resources before stopping this service. Uncancellable tasks are reported; killing the whole host interrupts every active turn on that runner. | roster identity probe (`/healthz` :8114) |
| `exec-host` (agent-runner only) | `.venv/bin/python -m services.agent_runner.exec_host.daemon` (spawns and supervises disposable `agent.execution.child` process groups over `$MEIVA_HOME/run/exec-host.sock` and runs the host memory-pressure guard) | roster identity probe (Unix-socket `ping` probe) |
| `memory-indexer` (**declared by the `meiva_memory` plugin**, not core — see `meiva_builtins/plugins/meiva_memory/services.py`, which re-exports the declaration in `service_declaration/declaration.py`) | `.venv/bin/python -m services.derived.memory_indexer.daemon` (watchdog fs watch the gateway Vault notes subtree (`~/.meiva/gateway/vault/memory/` on combined units) + Gemini Embedding 2 → the selected memory search backend) | roster identity probe (`/healthz` :8105) |
| `memory-search`          | `.venv/bin/python -m services.derived.memory_search.daemon` (uvicorn on 127.0.0.1:19531 serving the exact-search store — in-memory matrix + npz persistence; the gateway and the indexer call it over HTTP when `MEIVA_MEMORY_SEARCH_BACKEND=numpy`) | `services.supervision.healthchecks.memory_search` (real POST /search probe :19531) |
| `embeddinggemma` (the one machine whose `MEIVA_MACHINE_HOST` equals `MEIVA_EMBEDDINGGEMMA_HOST`, gateway or runner; absent everywhere when that is empty — the default) | `<MEIVA_EMBEDDINGGEMMA_PYTHON or .venv/bin/python> -m services.derived.embeddinggemma.daemon --model-path … --device <cpu\|gpu> --revision … --model … --port <MEIVA_EMBEDDINGGEMMA_PORT> …` (LiteRT-LM raw-input `/v1/embeddings` + `/healthz` for EmbeddingGemma 2; verifies the model file's SHA256 against `MEIVA_EMBEDDINGGEMMA_REVISION` before serving; no database; see [EmbeddingGemma 2 HTTP provider](../../../docs/gateway_side/memory_indexer/embeddinggemma.md)) | `services.derived.embeddinggemma.probe` (`GET /healthz` must name the launched revision, model locator and device) |
| `frontend`               | `NEXT_PUBLIC_GATEWAY_PORT=<MEIVA_GATEWAY_PORT> .venv/bin/python -m base.cluster.frontend_build ensure --dir ui/web --gateway-port <MEIVA_GATEWAY_PORT> && cd ui/web && exec pnpm run start -p <app_port>` (Next.js prod build, **loopback-only bind** (`next start -H 127.0.0.1`); off-box browsers reach it only through the fleet UI gate on the entry port `:3000` — see Private-network deployment. The build-time port is injected from `MEIVA_GATEWAY_PORT` so the browser dials the gateway on the right port even when it is not the default 8000) | `services.supervision.healthchecks.frontend` (curl) |
| `browser` (agent-runner only, auto-detect display; opt-out `MEIVA_BROWSER_ENABLED=false`) | `.venv/bin/python -m services.desktop.browser.daemon` (headed real Chrome, dedicated profile `~/.meiva/chrome-profile/`, CDP :9222) | `services.supervision.healthchecks.browser` (HTTP probe `/json/version` :9222) |
| `otel-collector` | `<otel-collector-dir>/otelcol-contrib --config <otel-collector-dir>/config.yaml` (native Go binary installed by converge on the `lgtm-host` gateway and pure runners; unmarked gateway homes skip it; the gateway fans out only its cluster's labeled resources, pure runners relay with bearer auth; traces mirror locally; trace/log queues are bounded and file-backed (1 GiB on-disk cap each) while metrics use bounded memory; every full queue rejects the newest batch without waiting, and every exporter gives up after a bounded 15-minute retry window) | `services.supervision.healthchecks.otel_collector` (valid empty OTLP POST must return 2xx on the local `MEIVA_TELEMETRY_OTLP_PORT`; both that port and `MEIVA_OTELCOL_METRICS_PORT` holders must resolve to this collector binary and its live session record, otherwise only a verified stale same-binary holder is reclaimed; failed listener inspection is reported as unavailable and never triggers respawn) |
| `loki` (observability station) | Pinned native Loki under meiva-root | `services.supervision.healthchecks.lgtm` (owned listener + `/ready` success) |
| `prometheus` (observability station) | Pinned native Prometheus under meiva-root | `services.supervision.healthchecks.lgtm` (owned listener + `/-/ready` success) |
| `grafana` (observability station) | Pinned native Grafana under meiva-root | `services.supervision.healthchecks.lgtm` (owned listener + `/api/health`, database ready) |
| `browser-mcp` (agent-runner only, gated with `browser`) | `.venv/bin/python -m services.desktop.browser.mcp_daemon` (one shared `chrome-devtools-mcp` upstream attached to the headed Chrome, multiplexed over a Unix socket `~/.meiva/chrome-mcp.<cdp_port>.sock` to every agent's chrome bridge — serial, with per-connection page affinity so one Chrome client is shared instead of one per browser-using agent) | `services.supervision.healthchecks.browser_mcp` (Unix-socket `list_tools` probe) |
| `computer-mcp` (agent-runner only, platform-gated: signed permissions helper enabled + capable) | `.venv/bin/python -m services.desktop.computer.mcp_daemon` (computer-use executor: every desktop action through the signed permissions helper — serialized machine-wide, screen-coordinated (lease + FIFO queue + `release_control`), Vision OCR on snapshots, audited as `computer_action` + `computer_session_start/end` events, served over `~/.meiva/run/computer-mcp.sock`) | `services.supervision.healthchecks.computer_mcp` (Unix-socket lock-free `ping` probe) |
| `mcp-daemon` (agent-runner only) | `.venv/bin/python -m services.entrypoints.mcp_daemon` (ONE shared MCP daemon per machine, serving every agent over `~/.meiva/run/mcp_daemon.sock` — sessions isolated per client connection, replacing the old one-daemon-per-agent children) | `services.supervision.healthchecks.mcp_daemon` (Unix-socket `ping` probe) |
| `pty-sessions` (every host; POSIX only) | `.venv/bin/python -m services.agent_runner.pty_sessions.daemon` (every agent interactive shell on the machine: one process holds every pty master and the in-memory session table, serving a JSON-line protocol over `~/.meiva/run/pty-sessions.sock`; no database, no plugin. A session outlives an agent, an agent host or a gateway restarting; `meiva stop` closes the sessions and writes their owners' notices first, and a stop of the service itself closes what is left. A crash leaves only what the masters' hangup could not reach, swept at the next start from `~/.meiva/run/pty-sessions.json`) | roster identity probe (Unix-socket `ping` bound to the root-owned generation) |

Graceful-stop tests use a stdlib-only daemon so import-created child processes
do not determine the deadline. A `finally` marker proves SIGTERM reached the
daemon and cleanup began, independently of zombie-reaping timing. The forced
verdict is tested separately with a real deaf child and native backend.

`agent-host` explicitly selects the `agent` configuration profile; an explicit
profile takes precedence over `no_profile_marker`.
Roster probe tests check declared identity arguments with injected probes;
they do not establish live service reachability.
