# Gateway-Side Services

## What is it
Groupings of background services running on machines whose capabilities set includes `gateway` (single machine with `gateway,agent-runner` or pure gateway). The gateway capability owns data-plane-adjacent daemons: the HTTP gateway itself, frontend, cluster liveness and notice delivery, memory/vector stack, all selected into the host root manifest.

`services/docs/gateway_side/` is a **capability grouping, not a directory of code** — there is no `services/gateway_side/` package. Each daemon's code lives in a domain group under `services/<group>/<name>/` (groups: `wake`, `derived`, `entrypoints`, `backup`, ...); which side it runs on is a `ServiceSpec.capabilities` attribute, which cuts across the filesystem and cannot be expressed by co-location. This node and its children are the index layer for that attribute, the same way the domain roots under `docs/` are the index layer for the whole graph. Do not "fix" it by moving the capability split into the code tree — that deletes the only place the capability split is represented in the hierarchy.

## Service List
Source of truth = services in `build_services()` of `services/supervision/roster/composition.py` whose `ServiceSpec.capabilities` include `gateway` (the `GATEWAY` / `BOTH` groups), including plugin-declared entries folded in via `services.supervision.roster.plugin_services.plugin_services()` — this table is the **merged roster**'s gateway-side view.

| Service | Responsibility | File |
|---------|----------------|------|
| schedule-manager | Keeps one resident session alive per enabled schedule (reconcile + crash backoff/breaker, API sync requests) | [Schedule Manager — resident schedule sessions](schedule_manager.md) |
| memory-indexer | memory pool vector index | [Memory Indexer](memory_indexer/memory_indexer.md) |

## Also Owned by Gateway Capability, Documented Elsewhere
The following services also run on the gateway capability (core `GATEWAY` entries or plugin-folded-in entries), but their concept docs live in their own subtrees and are not repeated here:

- **browser_http** — consolidated browser HTTP/SSE surface hosted by `services/agent_runner/browser_http/`
- **frontend** — Next.js frontend (`ui/web/` subtree)
- **gate** — the public fleet UI entry, an ordinary gateway `ServiceSpec` owned by root. It uses the `frontend` entry-port slot and proxies the Next.js app on the separate `app` slot. Root readiness checks `GET /__meiva/healthz` and the captured listener lineage; status shows Gate in the ordinary service table. Gate stops with its selected application tree during planned downtime. See [Gate authentication and maintenance projection](../../entrypoints/gate/docs/gate.md).

## Key Dependencies
- [Root deployment wiring](../../supervision/meiva_root_glue/docs/meiva_root_glue.md) — root probes and supervises the selected service manifest.
- [Background Services Overview](../services.md) — upper-level index of grouping and capability distribution
