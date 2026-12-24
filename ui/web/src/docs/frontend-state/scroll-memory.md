# History-Entry Scroll Memory

The document never scrolls (h-full chain; every page scrolls inside its own
element), so the browser's history scroll restoration has nothing to restore:
a back/forward remount would reset each container (timeline re-pinned to the
newest message, terminal to its tail). Every scrolling surface saves its
position under the history entry it belongs to — keyed by
`router.bfcacheId`, which the client router keeps across back/forward,
`router.refresh()`, and search-param-/hash-only navigations and hands out
fresh only when a push/replace lands on a new segment (vendored Next 16.3.4
use-router docs), independent of `cacheComponents` — so a restore happens
only on a return to a kept entry; a first visit keeps its own default, and a
search-param-only switch (e.g. `?agent_id=`) shares the previous home
visit's slot. The record carries a content key (agent / agent+session): a
mismatch drops the position instead of restoring it onto other content.
The home timeline keeps its own place record under the same entry key
(`components/timeline/anchor/saved.ts`). A reader who left in history returns
to their row and viewport offset, within the available scroll range.
A reader who left at the tail keeps the latest human message or visible reply
as a watermark. On return the timeline opens at the tail bounded by unread
content, as described in [Timeline sticky scroll](../frontend-components/timeline-view/sticky-scroll.md).
Reaching the natural end or using the down arrow resumes following.

## What a tab keeps per Agent

Switching to another Agent and back, or reloading the page, returns to the view
that was left. `lib/state/agent-session.ts` is the one place that stores it, in
the tab's `sessionStorage`; when the browser refuses that, in the page's memory,
which lasts until the next page load. `agentRecords` keeps one map from Agent to
record per kind of state, capped at the 64 Agents saved last, each for 7 days.

| State | Key | Owner |
|---|---|---|
| The row being read, and its offset | `meiva.timeline.reading-bookmarks.v1` | `components/timeline/anchor/saved.ts` |
| Turns and cards opened or closed by hand, the newest 200 of each | `meiva.timeline.expansions.v1` | `components/timeline/view/use-timeline-expansion.ts` |
| The dock's open tab ([rules](shared-context/questions.md#returning-to-an-agent)) | `meiva.dock.v1` | `components/conversation/dock/kept-dock.ts` |
| Composer draft and quote, one key per Agent | `composer-draft-*`, `composer-quote-*` | `components/conversation/composer-session.ts` |

It is per tab, not per device: two tabs can look at the same Agent in two places,
and a new tab starts with the default view.

A switch within the page prefers the in-memory place, which also holds the row's
content and the tail watermark; a page load opens on the stored row. Following
the tail removes the stored row, so a reload from the tail opens on the latest
rows. The stored row carries its `seq`, the Host's order, so a row that is no
longer loaded is read back to however far it lies
([opening a conversation](../frontend-components/timeline-view/sticky-scroll.md#opening-a-conversation)).

Parent: [Frontend State Management](frontend-state.md).
