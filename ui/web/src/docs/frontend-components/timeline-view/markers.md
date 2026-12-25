# System markers

`components/timeline/model/marker-classify.ts` classifies every rendered `system_marker`
item by its `source` and `payload` into collapsible `MessageCard` families —
`background_task` (`background_task` / `task-notification`), lifecycle
transitions, memory recall, guidance notes, `system_notice` (`status:*` payloads),
and `error` (`error:*`) — so no status line, task return, or receipt ever
dumps bare text into the timeline. Every rendered marker
belongs inside a Work Block and starts collapsed (`fixedDefault: false`), except the
`status:failed` card below.
`components/timeline/markers.tsx` owns rendered marker visuals (`markerVisual`) and
bodies (`MarkerBody`, `ErrorMarkerBody`). All marker families share the same borderless monochrome
`CardHeader` chrome inside a `TurnBlock` (no colored accent overrides); titles are the plain English strings owned by
`markers.tsx`.

The vocabulary is generated, not mirrored: `NOTE_TAGS` in
`lib/contracts/constants-generated.ts` comes from the backend `NoteTag` enum
(`scripts/codegen/dump_frontend_constants.py`, kept fresh by the
`constants-codegen-fresh` hook). `LIFECYCLE_TAGS` and `MEMORY_SOURCES`
are typed subsets of it, and every other member is a note, so a new backend tag
renders as a generic note with no frontend change.
`isSilentMarker` owns which markers the conversation timeline hides, and it hides
nothing that carries a `NoteTag`: every note the agent read renders, including the
`non_human_wake` recency reminder and `reply_visibility` (replacing the silent filter those two used to have). Only the ephemeral bookkeeping
payloads below are silent, and a recognised tag is never judged by its payload — a
note whose body reads like machinery still renders. Archived markers with source
`task` render as ordinary notes.

Non-`NoteTag` markers inside the Work Block follow one card-based dispatch:
`compact_done` and `compact_request:*` are silent (`marker-classify.ts`); `cancelled` and
`status:Cancellation requested.` (legacy rows) are silent (the stop button has no
UI noise); `source === "background_task" | "task-notification"` renders a
`Background task` (`Terminal`) card whose expanded body strips a leading `status:`
prefix via `stripStatusPrefix`; `payload.startsWith("error:")` renders an `Error`
(`AlertTriangle`) card whose expanded body mounts `ErrorMarkerBody` (`data-testid="marker-error"`
and `data-quote-body`); any other `payload.startsWith("status:")` (including
`scheduled_wake`, `queued_input_revived`, `unknown`, `null`, or any unknown source)
renders a `System notice` (`Info`) card whose expanded body strips `status:`;
any other source renders a plain `Note` (`Info`) card with its payload.

The Host writes a turn status note when a turn does not complete
(`meiva_meta_harness/agent_host/invocation/settlement/turn_rows.py`). Its
`source` is classified before the payload: `status:interrupted` renders the
`Interrupted` (`Hand`) lifecycle card, and `status:failed` renders the `Error`
card. A `status:failed` note says why the user got no answer and what to do about it, so
`classifyItem` makes it primary: its card stands in the conversation between Work Blocks and
starts expanded.

The Host also writes a `status:failed` note where something is missing: a turn, a Bridge item or a
notice that the timeline refused
(`meiva_meta_harness/agent_host/invocation/settlement/timeline_display.py`). Once the missing part
is shown, the note gets the source `now_shown`, and `isSilentMarker` hides it. The row itself stays,
because the change feed cannot tell a client to drop one.

The Host writes a row with the source `harness_handoff` when an Agent changes harness
(`meiva_meta_harness/agent_host/invocation/host_runtime/interactions/runtime_overrides/handoff.py`).
It is classified by source and renders as a `Harness switch` (`ArrowLeftRight`) card. The text is
`Harness switched from a to b because <reason>.`, followed by a blank line and the predecessor's
letter when there is one. `parseHarnessSwitch` reads the two harnesses from the first line, and the
collapsed title becomes `Harness switch · A → B` with each harness shown by its display name
(`lib/harness/harness.ts:harnessDisplayName`; an unknown value is shown as it is). The expanded
body shows the reason with the same names (`harnessSwitchBody`), then the whole letter as Markdown.
A text that names no harnesses keeps the plain `Harness switch` title and is shown as it is.
Tests on both sides share the rows in
[harness_handoff_pages.json](../../../../../../base/api_contracts/tests/fixtures/harness_handoff_pages.json).
It is an ordinary work-level row: it folds into the surrounding Work Block beside
thinking and tool rows, starts collapsed, and adds no divider and no primary message:
a switch draws no boundary. It is a wake marker for active-time summaries, so the idle gap between the
two sessions is not counted as work: `work-span.ts` treats it as standing context, so it never
sets either end of a Work Block's span. A harness switch shares no conversation with the
new harness; the card only records that it happened.

`data-testid="marker-error"` is the stable assertion hook for the error path.

## Relationship to Other Nodes

- [Timeline View](timeline-view.md) — the item list that hosts system markers.
- [Message Metadata Contract](../../../../../../base/agents/messages/docs/kwargs.md) — the backend NoteTag closed set `NOTE_TAGS` is generated from.
