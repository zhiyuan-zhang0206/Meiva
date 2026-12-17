# Thin front ends over one host capability service

## Context

Station 3 of [the five-station architecture](../2026-12-17-five-station-post-pg-architecture.md)
puts `HostSDKServer` (Unix socket) and `/mcp` (HTTP) over one `HostCapabilityService`. The
operator side did not follow. `meiva agents questions` and `answer` read the cluster live roster
(`/api/chat/live/agents?focus=<uuid>`) to find the agent's placement generation and pinned it as
`?generation=` (#9975, then #9986), because the host's generation-less questions route served
only External MCP agents. `meiva agents timeline <uuid>` needed no such lookup: the host relays
it to the owning node through the peer directory. One operation had two shapes, and the client
carried a cluster routing decision.

Two decisions of 2026-12-18 state the same principle for other layers:
[external harness CLIs own their truth](../2026-12-18-external-cli-owns-its-truth.md) (#9969)
and [host configuration topology](../runtime/hosts/2026-12-18-host-config-topology.md) (#9974).
Each fact has one owner. The host is the outer communication layer, and consumers translate
rather than duplicate.

## Decision

1. **One capability layer, thin transports.** Each operation has one implementation in the host.
   Its transports only translate:
   - HTTP is the operator transport, used by both the web UI and the CLI (the CLI help calls it
     the "Node gateway");
   - `/mcp` serves external agents;
   - the Unix-socket SDK serves native agents.
2. **The host routes.** The host authorizes every call and resolves which node owns the agent
   and at which placement generation, relaying to the owner where needed. A route addressed by
   agent alone works for every agent kind: placed on this node, placed on a peer, a hidden
   worker, or an External MCP agent. The placement generation is the host's internal fact: an
   operator selects an agent by UUID or alias and a turn by inbox id, never by generation. Where
   the host must not act on a turn from a superseded placement, it checks that itself and
   answers a clear refusal. Only the web UI's open Chat view still pins the generation it shows,
   so it never acts on a newer placement than the one on screen; the host refuses a stale pin
   rather than retrying it.
3. **Clients are front ends.** A client parses arguments, loads its host-local credential, may
   supply idempotency keys, and formats output. It performs no roster or placement lookups,
   generation resolution or cross-host decisions, and it does not reimplement host business
   rules.
4. **Caller identity is explicit at the service.** Whether a call comes from an operator or an
   agent is explicit in the call that reaches the service (the operator principal or the agent's
   process-scoped SDK subject). A transport never infers it from which socket or port it used.
   This is the rule for new and changed operations; existing ones converge on it as they are
   touched.

## Alternatives rejected

- **Keep the lookup in the client and make it cluster-wide** (#9986). It works only while every
  client copies the roster logic. The roster is also eventually consistent, so the client picks
  a generation that can already be stale, and it cannot recover from a conflict it did not cause.
- **A shared client-side routing library.** It hides the duplication without removing it.
  Every transport (web, CLI, MCP, SDK) would still depend on the cluster topology.
- **Route in the HTTP gateway.** The gateway is one transport. Routing there would leave MCP and
  the SDK without it, and authorization would be split from placement.

## Consequences

- Questions, answers and steps use the same agent-addressed route as timeline and send
  (`interactions/operator_routing/current_placement.py`), so the CLI lookup is gone. `reconcile`, `settle` and
  `cancel` take the turn's inbox id without a generation. Reconcile and settle act on the
  agent's quarantined turn whatever placement claimed it, so the operator always has an exit;
  cancel refuses a turn that is not the current placement's. Whether the host needs
  placement generations internally at all is a separate topology question, not decided here.
- Operator routes take an agent by UUID or number, and the host resolves the number
  (`interactions/operator_routing/agent_ref.py`). The CLI's alias lookup (`/api/agents/aliases/{n}`) and the
  `aliases` pin in its connection file are deleted; a lookup is not a front-end step. New per-agent operator
  capabilities, such as agent labels, reuse that route instead of adding client lookups.
- When a peer refuses a forwarded generation-less call because the directory's generation went
  stale, the host refreshes its directory and asks once more. The refusal happens before
  anything is applied.
- Remaining client-side lookups are tracked as leaks, not accepted patterns. The first sweep is
  listed in the pull request that introduced this record.
