# SDK installation lifetime

An SDK installation retains the Clock value its root supplied (`Installation.clock`).
Timestamped operations obtain their clock from a bound context, or from the
installed clock when unbound; a partial context missing a
clock fails explicitly rather than borrowing the installation.
`meiva.sdk_surface.context.process.process_context.loaded_code_image()` returns the immutable
first-load code fact and does not reread a moved checkout on reload or late
attachment.

SDK recorders read the execution tally when a call is admitted, so changing context
mid-call cannot move its count. A caller with no bound context counts nothing and
creates no MeivaContext.

## The reversal ledger is data

`Installation.undo` records SDK disables and call counting in application order.
Uninstall and rollback reverse those records newest-first. The project-context
reader and skill providers live on the installation value.

SDK disable records preserve the prior attribute, module cache entry and help export
position. An uninstall reverses additive disables before removing the call recorders, then reverses
start-up disables. If an External replacement fails, the loader
reinstalls the prior surface and replays its disable batches at their original phase.
External call counting discovers declared callables without evaluating dynamic help properties.
MCP calls are counted at the shared call funnel.

Parent: [SDK Surface — meiva.* Tool Overview (Index)](sdk-surface.md).
