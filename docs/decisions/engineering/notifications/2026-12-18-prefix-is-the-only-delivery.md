# Prefix visibility is the only reply delivery

## Context

[User delivery modes](2026-11-06-user-delivery-modes.md) kept a per-Agent
`user_delivery_mode` (`naive`, `prefix`, `sdk`). The setting reached a host only as
a registry field or a home's `.env` default. In practice every Agent ran the default
`prefix`, and no `.env` set it. The other modes were code paths no Agent ran.
[Host configuration topology](../../runtime/hosts/2026-12-18-host-config-topology.md)
removes `.env` defaults and keeps a per-Agent setting only for an operator use case
with a CLI.

## Decision

Every reply uses the prefix protocol: the first line of an assistant text block is
`MEIVA_DISPLAY_TO_USER` or `MEIVA_HIDE_FROM_USER`, and the host leads every harness
input with that rule. The `user_delivery_mode` setting and its naive and sdk
branches are deleted. Historical records keep their stored `reply_mode`, and the
readers that decode them stay.

## Alternatives rejected

- **Keep the setting with `prefix` as its only default.** A setting nobody changes
  is a parallel plane with untested branches. It returns only with an operator use
  case and a CLI.
- **Keep the naive branch for external harnesses.** A harness that ignores the
  rule gets its text folded into Details and the existing correction, which is
  the same outcome as for a native Agent.

## Consequences

A stored registry row that still carries `"user_delivery_mode": "prefix"` is read
without it. A row with any other value fails to load until an operator removes the
key.

Amended by: [A tool carries replies during a turn](2026-12-24-a-tool-carries-replies-during-a-turn.md)
