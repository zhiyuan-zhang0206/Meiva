# SDK installation lifetime

An SDK installation retains the Clock value its root supplied (`Installation.clock`).
Timestamped operations obtain their clock from a bound context, or from the
installed clock when unbound; a partial context missing a
clock fails explicitly rather than borrowing the installation.
`meiva.sdk_surface.process_context.loaded_code_image()` returns the immutable
first-load code fact and does not reread a moved checkout on reload or late
attachment.

SDK recorders capture the bound caller's identity and tally when a call is
admitted, so changing context mid-call cannot redirect its `sdk_call` event. An
unbound Python caller is recorded as a system caller without creating a
MeivaContext.

## The reversal ledger is data

`Installation.undo` records SDK disables and metering in application order.
Uninstall and rollback reverse those records newest-first. The project-context
reader and skill providers live on the installation value.

SDK disable records preserve the prior attribute, module cache entry and help export
position. An uninstall reverses additive disables before removing metering, then reverses
start-up disables. If an External replacement fails, the loader
reinstalls the prior surface and replays its disable batches at their original phase.
External metering discovers declared callables without evaluating dynamic help properties.
MCP calls remain metered at the shared call funnel.

Parent: [SDK Surface — meiva.* Tool Overview (Index)](sdk-surface.md).
