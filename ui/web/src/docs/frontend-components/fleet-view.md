# Fleet View

## What it is

Fleet shows agent relationships and work status without opening a conversation. The graph fills the available space on desktop and mobile. Select an agent to open its conversation and answer a question.

## Sub-components

- **GraphView** (`graph-view.tsx`) — force-directed relationship graph: spawn/fork/resurrect lineage + attenuated message traffic. Every agent edge is solid and muted gray; message and lineage edges remain distinguished by opacity/width. Nodes use Working and Idle. Historical status values in the graph payload render as Idle. If an intermediate parent is absent, its descendants connect to the nearest ancestor present in the graph. The shared roster supplies the ancestor links even on a direct `/fleet` load.
- **ForceGraph** (`force-graph.tsx`) — canvas rendered by GraphView; hover card geometry, safe-zone bridge, dark-mode edge legibility, and large-graph settle timing live in [Force Graph](force-graph.md).
- **ForceControls** (`force-controls.tsx`) — force-directed layout sliders. `useForceParams` stores the tuning in `display.graph_force_params` using debounced writes.

## Relationship to Other Nodes

- [Force Graph](force-graph.md) — hover card placement, safe-zone bridge, edge legibility, navigation prop wiring, and 200-node settle timing.
- [Frontend Components](frontend-components.md) — the catalog this surface was split out of; the conversation view and settings/auth components live there.
- [State Management](../frontend-state/frontend-state.md) — where the `display.*` settings above are persisted, and which selections stay per-device instead.

## Question interaction

`QuestionsForm` shows one open question at a time above the composer. Left and right
controls switch between questions. Submit sends the whole queue in one request.
Questions have three types: text, single select and multi select. Ordered choices
use native radio/checkbox rows, numbered by their immutable array position.
Single and multi select both show an optional comment textarea at all times.
Selection and comment are independent. A comment alone is also a valid answer.
Text answers and comments use growing textareas. Enter activates the shared Submit action, Shift+Enter adds a line break, and
Submit sends the batch.
Failed submissions retain input and reuse the existing operation key; a 409
disables the stale question. A question card shows no priority, blocking or expiry:
every question is P2, never blocking and never expires.
