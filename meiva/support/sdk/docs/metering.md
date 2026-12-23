# SDK-call metering

Every public SDK entry writes one `sdk_call` event with the function's dotted name in `fn`
(`telemetry.py`). Nested public calls each write their own event. Feature wrap layers share one
final installed recorder for the same public function.

The recorder reads the caller's identity and tally before the body runs and passes both explicitly
through `run_metered` / `run_metered_async`; the call keeps its own copy of the identity, so an
attachment change, a nested call or a concurrent call cannot relabel its event. Direct `emit()`
callers supply their identity mapping themselves.

The execution child binds an `SdkCallTally` on its process-local `MeivaContext` only while agent
code runs. Ordinary execution threads share the same lock-protected counts. Calls without a tally
still emit events. `MeivaContext.describe()` omits the tally.

See the accepted public-entry counting decision in
`docs/decisions/engineering/design/simplification/2026-10-09-explicit-runtime-ownership-boundaries.md`.

## Emission failures

The SDK emitter call owns no network retry or generic sink fallback. An error after a body
succeeds propagates to the caller without executing that body again. When the body already raised,
its exception and cause remain primary and the emission error is attached as an exception note.
Both outcomes still count the call in the tally.
