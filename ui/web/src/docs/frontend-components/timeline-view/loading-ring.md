# The loading ring

`components/timeline/overlays.tsx` shares one ring between the reader's
older-page request and initial source qualification.
Each draws an arc with a 15% opacity track and an 8-unit radius in a 24-unit
box. Both top loaders — the older-page overlay and the initial-qualification
overlay — sit inside the same non-interactive floating disc surface as the
scroll-to-bottom control (`size-9 rounded-full bg-background border
border-border shadow-md pointer-events-none`), keeping a solid bordered boundary
instead of floating bare over retained message text. Both overlay the top of the
viewport without changing the message layout, horizontally centered below the
floating header (`left-1/2 -translate-x-1/2 top-14 z-20`) in `TimelineView`'s
relative wrapper, independent of the message column width.

`TimelineView.loading` means the selected source has not completed its initial
read or qualification handoff. It presents the initial-load ring even when retained
rows are available; row count does not establish source readiness. The same ring
shows while a conversation's rows are hidden until their opening place resolves
([sticky scroll](sticky-scroll.md)): retained rows that hold the saved place show at
once under the ring, rows that do not stay hidden behind it. An initial
read takes precedence over a reader's older-page ring. Both suppress the inline
first-step `PendingLiveActivityWindow` row (`!loading` in `TimelineGroupList`,
where `TimelineView` passes `loading || readerLoadingOlder`), so source and
reader loads present only the top ring without a competing bottom `Working for Xs` row.
Background paging retains its existing invisible presentation.

Once the source is ready and no reader older-page load is active, an active turn
whose triggering message is on the timeline (see "A queued message is not work in
progress" in [deep collapse](deep-collapse.md)) with no group or only a trailing human
prompt presents the inline
`PendingLiveActivityWindow` (`Working for Xs` led by the working ring, matching
`TurnBlock`'s collapsed header geometry without a disclosure chevron). A real
work group keeps its expandable `TurnBlock` content and status throughout reads.
Presentation never clears a run or applies a timeout; source failures release
`loading` through their owner and Home retains its existing retry/error UI.

A reader who asked for `prefers-reduced-motion: reduce` gets the same ring
breathing (opacity only, `animate-pulse`) instead of a frozen frame: a still ring
reads as a stuck loader, not a busy one.

The ring is mounted for one reader request and stays that same element until the
request lands: a re-render reuses the `<svg>`, and a CSS animation restarts only
when its element is created or its animation name changes, so the spin runs on
rather than starting over.
The reader request alone presents the older-page ring. See
[Timeline history paging](history-paging.md).

## The working ring is not a loading ring

A loading ring waits on a read. **`WorkingRing`** (`components/ui/working-ring.tsx`)
strictly means **`working`** — foreground execution on this node itself (streaming LLM
output, streaming a tool call, or executing a foreground tool call), as defined in the
[canonical liveness vocabulary](../../../../../../docs/conventions/architecture/vocabulary.md#agent-liveness-and-descendant-vocabulary).
It applies uniformly across the Timeline, Sidebar, and Inspector.

The composer dock's Steps list is the one other use, and there the ring shows a step's
status, not that the agent is running. The icon follows `step.status` alone:
`in_progress` always turns the ring, `pending` (not started) shows an empty circle, and
`paused` (started, waiting for a person or an external result) shows the pause icon, whatever the
agent, its background shells, or its descendants are doing.

- **`active && !working` does NOT spin `WorkingRing`** as an agent indicator. Held
  schedules, background commands/tasks, and active descendants are represented by their
  schedule, background, and descendant indicators and by the `Active` state label instead.
- **`unavailable`** (unreachable host, bridge, or session) never spins `WorkingRing`
  and is never collapsed to `idle`.

Visually, `WorkingRing` is a 15% track with a light that brightens over half a turn to
its leading edge and circles once every 2.7s. Every working ring pins its CSS animation
`startTime` to `0`, so all of them on the page turn together, including one mounted
mid-cycle. Under reduced motion it breathes in place, like the loading ring.
Working states carry no text shimmer; the ring is their one signal.
