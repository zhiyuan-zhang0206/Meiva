# Agent Cross-Process Contract

## What it is

`base/api_contracts/agent_contract.py` — the cross-process data contract between agent processes and the Host: pure type definitions, no implementation. Both sides communicate over HTTP and must share the same status enums.

## Core responsibilities

### Status and result enums
- `AgentStatus` exposes `RUNNING` for an admitted turn and `IDLING` while awaiting input.
- `LivenessState` owns observed reachability (`online` / `offline` / `unknown`), independently of
  turn status. Directory, snapshot, inspector, and Fleet projections use the same vocabulary.

## Key dependencies

- [Message Metadata Contract](../../../base/agents/messages/docs/kwargs.md) — the sibling contract module: the message-level half, typing the `meiva_*` metadata inside a message's `additional_kwargs` where this module types the HTTP wire between the two processes
- [Agent Lifecycle](../../../meiva_harness/agent/docs/lifecycle.md) — the host applies native lifecycle commands under exact-incarnation ownership.

## Entry points

- `base/api_contracts/agent_contract.py:AgentStatus.RUNNING` — status enum value
