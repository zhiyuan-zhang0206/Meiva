# Gateway Agent API

`gateway/agents/` owns agent HTTP routes, request validation, durable acceptance
and response projections. Its `history/` package serves conversation and
timeline reads. Native lifecycle execution remains with the home runner and
agent host; an HTTP acceptance does not prove that execution completed.

Directory, launch receipts, history rendering and understanding requests retain narrow
readers from their gateway
lifespan's `ConfigBoot`. Window limits, retained depth, model defaults and clock
policy are read at the original operation boundaries; another lifespan's overlay
cannot alter them. A gateway profile without the agent domain reads understanding
switches freshly from its own authority's unit file, preserving the field defaults.

## Component owners

The V2 timeline reads indexed events and resolves each body from its source. A known agent without an active stream receives a valid empty page with null active context and epoch. The browser explains that the earlier history was not migrated. An unknown agent returns 404. Source and storage failures remain explicit. `conversation-snapshot` serves pending inputs and token usage.

- [Agent Router Surfaces](agents-router/agents-router.md) — lifecycle, list, state and per-agent read surfaces.
- [Guarded Agent Creation](guarded-creation.md) — keyed creation and original birth acceptance.
- [Cancel and Compact Requests](control-acceptance.md) — cancel and compact acceptance, separate from native application.
- [Guarded launch retry acceptance](launch-retry.md) — explicit native launch retry.
- [System Note Acceptance](system-note.md) — system-note writes.
- [Reply Suggestion](reply-suggestion/reply-suggestion.md) — gated, drafted reply shown in the empty composer.
- [Question Operation Receipts](operation-receipts.md) — keyed question operation receipts.
- [Completion notice digest](completion-notice-digest.md) — completion notice reads and digest ownership.
- [Agent Cross-Machine Transfer](agent-transfer.md) — cross-machine workspace and ownership transfer for quiescent native agents.
