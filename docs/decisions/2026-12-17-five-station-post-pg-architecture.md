# Five-station post-PG architecture: one host kernel, one front door, one extension boundary

Decision (2026-12-17): after the Postgres retirement the platform converges on five
stations. Each station names what is retired, what is kept, and the single mechanism that
replaces the retired ones. Stations describe the end state; the Waves below fix the order
in which the cuts land.

Why: the cluster still carries three overlapping generations of the same job (supervision,
config distribution, plugin loading, a second event bus, a dual frontend). Every deploy has
to reason about all of them, which is how a launchd entrypoint importing repository modules
took two machines down on 2026-12-17. One mechanism per concern makes a deploy a statement
about one tree (`<host_home>/releases/<release_id>`), not about a pile of history.

## Station 1: host topology and supervision retirement

- Retire `services/supervision` (`meiva_root`), `base/deploy`, `entrypoints/gate`,
  `cli/commands/converge`, `~/.meiva/source` and `~/.codex/staging`. `host_deploy` and its
  `deploy.git` / `shared/` pools are the only deploy path.
- Keep the signed `MeivaPermissionsHelper.app` (signing identity `Meiva Local Signing`) as
  the single-root TCC permission ancestor of `agent_host`. Re-adoption of already running
  children by PID must be idempotent so a helper restart never duplicates a process.
- Respect the SSH-versus-GUI boundary: anything that needs the user session is addressed
  as `launchctl gui/<uid>/<label>`; an SSH shell is never assumed to share that domain.
- Single origin: `agent_host` serves a front door on its browser port (`:8280`, the port the
  whole fleet already runs) that reverse-proxies the internal Next.js server on `:8290`. Moving
  them to another pair is a separate change, not part of this decision. The `:3000` /
  `:8000` Apache layer and the SSH tunnels that fed it are retired. Since #10182 public
  ingress is outside Meiva: the tunnel, routing rules and path allowlists are operated as
  external infrastructure, and network tools stay out of the repository.
- A `ProcessSupervisor` abstraction has two host implementations, `LaunchdSupervisor` and
  `SystemdSupervisor`, plus an immutable Docker OCI mode where the image is the release.
  Launchd jobs are launched directly by `launchctl`; the permissions helper is the TCC
  permission ancestor, not the launcher.
- Agent-created `com.meiva.*` workloads are migrated off `~/.meiva/source/.venv` onto
  release-independent interpreters before that tree is deleted.
- Launchd entrypoints (`node_entry.py`, `web_entry.py`) stay 100% Python stdlib: launchd
  starts them with the bare toolchain interpreter, no venv, no `PYTHONPATH`.

Rejected: keeping `meiva_root` as a second supervisor beside launchd (two owners of one
process list); running the front door as a separate Apache/nginx job (another config
surface and another thing to deploy).

## Station 2: `agent_host` kernel decomposition

- External MCP agents (`#17`, `#18`, `#19`) are driven by an `ExternalMcpDriver` and
  persist into the standard per-agent `agent.db`. About ten `external_*` tables in
  `host.db` are dropped; a slim `host_sync_outbox` stays for `summaries`, `attention` and
  `usage_balances`.
- Mid-turn blocks are projected into `agent.db` in real time, following Phase 2 of the
  2026-12-04 runtime protocol decision. A one-time backfill fills `reply_ref` text and
  steered-group attribution for existing rows.
- Turn recovery is a three-way causal decision gated by Writer Isolation:
  quiesce or cancel ends in `FAILED(INTERRUPTED)`; a daemon restart catches up the tail of
  all four local harnesses and ends in `COMPLETED` or `FAILED(INTERRUPTED)`;
  `EXECUTION_UNCERTAIN` becomes a narrow `QUARANTINED` state with a loud alert and a
  one-click resolution in the web UI.
- PG migration receipts are retired. `delta_read_compat` stays only until legacy delta
  checkpoints have been compacted.

Superseded in part (2026-12-18): for external harnesses, turn recovery and the quarantine state
are replaced by record projection and the graceful stop protocol in
[external harness CLIs own their truth](2026-12-18-external-cli-owns-its-truth.md).
Superseded in part (2026-12-19): the delta read compatibility layer and its
`delta_read_compat` reconstruction log event are retired; legacy delta checkpoints are no
longer reconstructed on read.

Rejected: a parallel external-agent store in `host.db` (a second source of truth for the
same turns); automatic retry of `EXECUTION_UNCERTAIN` turns (it can run a tool twice).

## Station 3: harness, protocol and capability unification

This station separates the Meiva Meta-Harness (MMH) from the Meiva Harness (MH).

- The dynamic `PluginManifest` engine is retired. Nine `lm_*` plugins fold into a static
  `ModelCatalog`; the five surviving builtins become explicit modules. MCP plus Skills is
  the only extension boundary, and `host_deploy` syncs skills into each `provider_home`.
- `HarnessDriver` emits Agent Runtime Protocol frames directly.
- Private transcripts of `harness="meiva"` leave the MMH `agent.db` and live in
  `state/agents/<uuid>/meiva_harness.db`. `NativeDriver` / `host_native` are renamed
  `MeivaHarnessDriver` / `meiva_harness`; the word `native` is reserved for bare-metal OS
  processes.
- `HostSDKServer` (Unix socket) and `/mcp` (HTTP) are two transports over one
  `HostCapabilityService`. The legacy `gateway_client` is dropped.

Rejected: keeping the manifest engine for third-party plugins (MCP already covers that
boundary with a process isolation story).

### Addendum (2026-12-18) — MH on the shared adapter contract

Station 3 will bring MH onto the same
[adapter contract](../../base/lm/harness/docs/harness.md) as the external harnesses.
MMH will use `HarnessCapabilities` for harness-specific behavior.

At `ed10033df8`, direct equality and identity comparisons with `Harness.MEIVA`,
`Harness.MEIVA.value`, or the string `"meiva"` on harness values accounted for
37 sites in 21 non-test Python files. Of these, 20 sites in nine files were under
`services/agent_runner/agent_host/`, including `invocation/host_native.py`,
`invocation/host_turn.py`, and the `host_runtime/interactions` usage ledger and
activity code.

## Station 4: config, schedules, semantic memory and observability

- `base/config` (`ConfigBoot`, `MEIVA_CONFIG_FETCH`) is retired. `host.json` shrinks to a
  static node bootstrap under 2 KB; the agent roster moves into `host.db` / `agent.db`.
- Schedules unify in `HostScheduleEngine`: `AgentSchedule` rows live in `agent.db`,
  `NodeSchedule` rows in `host.db`.
- `memory_indexer`, `memory_search` and `embeddinggemma` (`services/derived`) are kept and
  promoted to `ConfigBoot`-free `host_deploy` managed sidecars wired into
  `HostCapabilityService`.
- The two `browser` sidecars merge into one.
- Telemetry stays slim: `host_telemetry` (OTLP) to `otel-collector` to LGTM. The legacy
  `base/events` PG bus is dropped.

Superseded in part (2026-12-18): the telemetry line is replaced by
[observability is local log files](observability/2026-12-18-local-logs-no-central-telemetry.md);
`host_telemetry`, the OTLP export, the otel-collector and LGTM are deleted.

Rejected: retiring semantic memory with the PG stack (agents use it every turn); keeping
`ConfigBoot` for secrets (the host already owns credential delivery).

## Station 5: clients and engineering gates

- `ui/web` drops the `MEIVA_NODE_CHAT` / `frozenChat` split: `frozen-chat` becomes the
  single host transport.
- `ui/app` (`urls.rs`) collapses the `:3000` / `:8000` pair into the single `:8280`
  origin with an ordered fallback: `127.0.0.1:8280`, then Tailscale, then Cloudflare.
- `meizel` module boundaries and the 800-line file cap stay. Lints whose subject was
  retired above are pruned so the gate is one fast pass.

Rejected: a client-side feature flag per transport (it keeps both code paths alive).

## Waves

Each Wave lands only after the previous one is live on all four machines.

1. Host floor, single origin, supervision retirement. Helper PID re-adoption; the
   `:8280` front door and the `ui/app` fallback chain; semantic memory and the merged
   `browser` sidecar under `host_deploy`; wild agent LaunchAgents inventoried and brought
   under `ProcessSupervisor`; then `services/supervision`, `base/deploy`, `gate`,
   `converge`, `~/.meiva/source` and `~/.codex/staging` are deleted.
2. No plugins, no `ConfigBoot`. Static `ModelCatalog` and explicit builtins; skills synced
   by `host_deploy`; `base/config` retired and `host.json` cut to the node bootstrap with
   the roster in SQLite.
3. Runtime Protocol projection and `meiva_harness.db`. The transcript split and rename;
   one event model with mid-turn projection into `agent.db` plus the `reply_ref` backfill;
   Writer Isolation and three-way recovery across the four local harnesses.
4. One capability surface. `ExternalMcpDriver` and the `host.db` `external_*` drop;
   `HostCapabilityService` behind both transports; `HostScheduleEngine`; `base/events`
   removed; `ui/web` single transport and pruned lints.

Why this order: Wave 1 removes the second supervisor and second deploy path, so every
later deletion ships through one deploy mechanism. Wave 2 removes the config fetch that
the later kernel changes would otherwise have to keep working around. Wave 3 changes the
per-agent storage that Wave 4's external agents then join, instead of migrating them twice.

## Consequences

- Deploy verification is per release tree: `current -> releases/<release_id>`, the host,
  sidecar and web health endpoints, and nothing else.
- Each station's retirement is a deletion PR gated on its own replacement being live on
  all four machines, never the other way around.
