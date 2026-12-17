# Event contracts

`base/telemetry/events/` owns the declared OTLP event vocabulary and payload schemas.
Its component nodes describe the current contracts and implementation.

`base/telemetry/events/contract.py:EVENTS` merges the typed `EventSpec` declarations in
`base/telemetry/events/declarations/`. Payload schemas, categories, tiers and derived payload
key tuples come from that owner; `base/telemetry/events/registry.md` is generated from
it. `base.telemetry.emit` rejects undeclared event names.

## Documented components

- [Asserted External Caller Identity](../../../docs/caller-identity.md) — Asserted External Caller Identity.

`tests/test_emit_sites_declared.py` inventories recognized callee spellings with
literal category/name arguments. Dynamic or f-string names, pass-through values
and renamed callees it does not resolve remain outside this static census.
