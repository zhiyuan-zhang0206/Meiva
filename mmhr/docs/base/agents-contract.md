# Agent Cross-Process Contract

## What it is

`base/api_contracts/runtime/agent/agent_contract.py` holds the value types the agent processes and the Host share, with no implementation: the `Harness` values with their billing mode and adapter facts, what an availability probe can answer, and the event categories and levels.

## Key dependencies

- [Message Metadata Contract](../../../base/agents/messages/docs/kwargs.md) — the sibling contract module: the message-level half, typing the `meiva_*` metadata inside a message's `additional_kwargs` where this module types the HTTP wire between the two processes
- [Agent Lifecycle](../../../meiva_harness/agent/docs/lifecycle.md) — the host applies native lifecycle commands under exact-incarnation ownership.
