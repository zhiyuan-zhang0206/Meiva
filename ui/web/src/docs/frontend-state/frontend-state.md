# Frontend State Management

One writer per cache/flag: TanStack Query owns server data; Zustand,
sessionStorage and localStorage retain only the volatile, tab and device state
listed below.

## Three Mechanisms Division of Responsibilities

| Mechanism | Responsibility | File |
|---|---|---|
| TanStack Query | All **server data** (live roster, conversation timeline and head, work steps, questions, Inspector, Status, schedules), read through the host transport | `app/live-conversation/`, `lib/agents/` |
| Zustand `store.ts` | **Volatile UI state** (`activeId`, composer focus token, mobile sidebar drawer, `inspectorHours`, toast, search, Settings modal, question drafts); **not persisted** | `lib/state/store.ts` |
| Zustand `staged-uploads.ts` | **Staged attachments** per conversation and their in-flight uploads; **not persisted**, cleared when the session ends | `lib/state/staged-uploads.ts` |
| Zustand `local-sends.ts` | **Messages this page sent** until their timeline rows arrive, and failed sends on their way back to a composer; **not persisted** (see [sending a message](../frontend-data-flow/optimistic-send.md)) | `lib/state/local-sends.ts` |
| sessionStorage | **How this tab left each Agent**: reading position, expanded turns and cards, the dock's open tab, composer draft and quote (see [what a tab keeps per Agent](scroll-memory.md#what-a-tab-keeps-per-agent)) | `lib/state/agent-session.ts` |
| localStorage | **Per-device selections** (remembered conversation, left sidebar and Inspector panel open state) and library-managed panel widths. The [browser port](browser-port.md) documents how the app reads and stores them. | `lib/agents/use-conversation-selection.ts`, `lib/layout/sidebar-open.ts`, `lib/context/context-panel-open.ts` |

Server data is not mirrored into Zustand. The home route reads every hook once
in its composition root (`app/page.tsx`) and hands values to `home-view.tsx`.

## Reaching the browser

Every read of the page itself — its address, its two storage areas, its media
queries, its clipboard, its unload-safe beacon, the view it scrolls — goes through
one port handed down from the composition root, never through `window`. A test
mounts `fakeBrowser()` and reads what the component asked for instead of stubbing
a global. [Browser capability port](browser-port.md)
owns the port, its three-answer storage reads, and the fake.

## Timeline view anchor

The reader's place (the view anchor) and its one writer have their own
node: [Timeline sticky scroll](../frontend-components/timeline-view/sticky-scroll.md).

## History-Entry Scroll Memory

Per-container reading positions survive back/forward through the history
entry's `bfcacheId`; the save/restore path has its own node:
[History-Entry Scroll Memory](scroll-memory.md).

## Shared user context

The document reader, notification area, inspector view and file-change repair are
owned by [Shared user context](shared-context/shared-context.md).
