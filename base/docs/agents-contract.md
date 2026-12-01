# Agent Cross-Process Contract

## What it is

`base/api_contracts/agent_contract.py` — the cross-process data contract between agent processes and the gateway: pure type definitions, no implementation. Both sides communicate over HTTP and must share the same status enums, exception types, and wire error protocol.

## Core responsibilities

### Status and result enums
- `AgentStatus` exposes `RUNNING` for an admitted turn and `IDLING` while awaiting input. Legacy
  rows stored as `terminated` project to `IDLING`. The
  [write lint](../../scripts/lint/no_terminated_writes.py) rejects new writes of that retired value.
- `LivenessState` owns observed reachability (`online` / `offline` / `unknown`), independently of
  turn status. Directory, snapshot, inspector, and Fleet projections use the same vocabulary.
- `TerminationSource` describes historical row values for schema compatibility.

### Wire error protocol
- `ErrorReason` (StrEnum) is the error identifier on the SDK ↔ gateway HTTP wire. `agent_launch_failed` is the post-commit spawn case: the envelope and SDK exception preserve the committed `agent_id`, current state, and ID-based retry path.
- Gateway side: catches `MeivaAgentError` subclasses → response body `{"detail": str(exc), "reason": exc.reason}` + `exc.http_status`.
- SDK side: parses the response `reason` → looks up `EXCEPTION_BY_REASON` to reconstruct the same exception type and throw to caller (preserving the original message).
- `MeivaAgentError.__init_subclass__` enforces both `reason`/`http_status` ClassVars (missing → `TypeError` at import). `EXCEPTION_BY_REASON` is a literal table at the module end. New error = enum value + exception class + one table row.
- End-of-module check (`raise`, not `assert`, so it survives `-O`) requires the table to cover every `ErrorReason` and every `MeivaAgentError` subclass, each under its own `reason` — closing the "added enum, forgot class" and "added class, forgot row" gaps.
- `gateway/http/middleware/tests/test_agent_error_wire_equivalence.py` parameterizes `EXCEPTION_BY_REASON.values()` to lock down end-to-end roundtrips.

## Key dependencies

- [Message Metadata Contract](../agents/messages/docs/kwargs.md) — the sibling contract module: the message-level half, typing the `meiva_*` metadata inside a message's `additional_kwargs` where this module types the HTTP wire between the two processes
- [Gateway & CLI](../../gateway/docs/gateway-cli.md) — Agent creation commits identity and input through `base/agents/birth/spawn.py`. Runner-side launch and input delivery use `ops/lifecycle/`.
- [Agent Lifecycle](../../agent/docs/lifecycle.md) — the host applies native lifecycle commands under exact-incarnation ownership.

## Entry points

- `base/api_contracts/agent_contract.py:AgentStatus.RUNNING` — status enum value
- `base/api_contracts/agent_contract.py:AgentNotFound` — exception class (http_status=404, reason="agent_not_found")
- `base/api_contracts/agent_contract.py:EXCEPTION_BY_REASON` — reverse lookup table from wire reason → exception class

## Notes

- `GatewayUnavailable` represents a transport failure raised by the SDK. Wire errors are indexed by `EXCEPTION_BY_REASON`.
