# Frontend Components

## Conversation View (`app/page.tsx`)

The route (`app/page.tsx`) is the composition root: `HomePageRoot` reports the presented agent to `FocusReporter`, and `HomePageWiring` reads the live chat view (`useLiveChatView`), the conversation selection (`useConversationSelection`), the breakpoint and the context panel state once, then hands them as values to `HomePageView` (`app/home-view.tsx`), which renders from its props alone. `HomeLayout` mounts after breakpoint settlement, adds draggable Agent Tree/Context splits with isolated desktop/compact autosave keys, and keeps phone overlays.

A failed live roster read shows an inline error with Retry; a selected address with no live conversation reports that the conversation is unavailable. The first read of a conversation is retried three times, at the live stream's reconnect delays, while the failure is retryable; once that read has failed for good, an inline error with Retry says so. A failed send, Stop, steps read or later timeline read shows no banner above the Composer.

Node Chat keeps inbox turn outcomes in its runtime data. The conversation shows
accepted messages and replies with delivery, reading, or Stop feedback when it
affects the user. The composer stays clear of routine turn status labels.
A user message whose submission to the harness failed has an error icon
beside its bubble with a resend prompt on hover or activation.

- **AgentSidebar** — one header row of icons over the list, with display settings and creation behind popovers: [Agent Sidebar](agent-sidebar.md).
- **TimelineView** (`components/timeline/`) — the conversation timeline renderer; item kinds, dividers, cross-compact paging and deep collapse have their own node: [Timeline View](timeline-view/timeline-view.md).
- **Composer** — message input (file upload, content blocks, multimodal image_url, quotes); `disabled|idle|busy` states; busy reveals Stop (observes the agent's native work, then cancels it). Browser user sends always submit with `delivery: "steer"`, flushing all pending messages together into the running turn at its next tool-call boundary; every message is appended to the pending queue in arrival order. A message sent with `queue` from another caller (such as the CLI or API) still shows as queued in the timeline until it is picked up. Each Send click creates a fresh in-memory client message ID and posts the draft. During the request, the button spins and submission and attachment controls are gated. Staged attachments belong to the conversation, not to the Composer (`lib/state/staged-uploads.ts`): they keep uploading while another conversation or route is on screen and are there on return. They leave when sent, removed, their Agent is confirmed gone, or the session ends, and they hold back a deploy reload while any remain. The textarea stays editable to preserve Android IME input. A successful response refreshes snapshots and clears the text if it is still the submitted draft. An HTTP or network failure preserves the draft, quote, and staged attachments, so the user can retry or edit immediately. The timeline snapshot supplies pending Host messages, their quotes and attachment previews, and their transition into the timeline when claimed. Enter sends and Shift+Enter breaks the line here and in every other send-type field: [Enter sends](enter-to-send.md).
- **Chat view actions** — visibility, manual unread, and the seen cursor apply optimistically in `LiveChat` (`app/live-conversation/optimistic-view.ts`). Reading the tail advances the seen cursor to the newest loaded item of any kind (`tailSeq`), so a tail of hidden work or notices never keeps a chat unread. Selecting an unread live row while visible clears a manual mark immediately (deduplicated with `useLiveReadState`) or suppresses automatic unread while reading; in-flight roster queries are canceled at mutation start, settled overrides prune per-field monotonically (with post-settle fetch tracking for toggle/mark fields) so concurrent polls never flicker state back, and failed writes roll back with a toast.

The Composer reads drafts and submit attempts directly from `conversation/composer-session.ts`,
which owns the browser session storage and its single in-memory fallback. JSX
rows, attachment presentation and keyboard handling stay in `composer-helpers.tsx`.

- **Inspector** — the selected agent's current state and window statistics, shown in the context panel's Inspector mode. Sections render nothing when empty; only Activity makes its own read, and a cold failure there renders `InlineError`. Sections and their refresh ownership are in [Inspector Panel](inspector/inspector.md) and [reads and refresh](inspector/queries-and-refresh.md).
- **HeaderBar** / **UnifiedComposerDock** — current-agent title, the phone menu button that opens the sidebar and, on desktop with an agent, the PanelRight context toggle pinned to the bar's right edge; neither the composer nor Display settings carries a Details mode toggle (settled and live turns open their items the same way, only agent text output expanded). `UnifiedComposerDock` (`components/conversation/dock/unified-composer-dock.tsx`) consolidates Questions, Steps, Running (background shells + active descendants), and read-only Pending user messages into one upward-expanding tabbed dock directly above the untouched Composer; see [Questions above the composer](../frontend-state/shared-context/questions.md). **CopyButton** (`components/content/copy-button.tsx`)—corner copy for a code block whose surface offers it (the timeline's tool-call and tool-output blocks turn it off); `execCommand` fallback when Clipboard API fails.
Model, effort and harness names: [Model presentation](model-presentation.md).

Plugin status cards use full-width rows: primary `value`, secondary `detail`,
both wrap and preserve line breaks. No provider parsing. The sidebar popover
fits the viewport and scrolls within available height; empty/error/stale states
and update-age tooltips remain.

## Home shell chrome

The three columns' title bars, bottom rules, and edge-pinned controls:
[Home shell chrome](home-shell-chrome/home-shell-chrome.md).

## Scrolling

Every scrollable region renders through `components/ui/scroll-area.tsx` (`ScrollArea`): the native OS scrollbar is hidden and a thin overlay thumb fades in on hover or scroll and out after 800 ms, without taking layout width. No component writes `overflow-y-auto` / `overflow-auto` by hand; a capped list or popover sets `viewportClassName="max-h-..."` on the `ScrollArea` instead and the surrounding box clips (`OVERFLOW_HIDDEN`), so it hugs short content and scrolls past the cap. `viewportId` stamps an `id` on the real scroller (the Settings modal scrolls it back to the top on a category change), `viewportRef` and `viewportTestId` reach it too, and `showHorizontalScrollbar` adds a horizontal thumb for code or log boxes, and `showVerticalScrollbar={false}` with it makes a horizontal-only region (Markdown code blocks, tables, display formulas, Mermaid SVG, the file viewer, `Table`, the file-tab strip): Radix then clips the vertical axis, so wheel and touch gestures pass through to the enclosing `ScrollArea`, which still wakes its own thumb because the input handlers only count viewports that carry `data-scroll-y`. A horizontal region also observes its content wrapper's child, because globals.css pins the wrapper to the viewport width and only that inner element widens as a line streams in; give the child `w-max min-w-full` so its padding survives the scroll. Radix's content wrapper is forced to `display: block`, so children cannot size themselves with `h-full` against it: give a fixed-height child an explicit height, or stretch the wrapper from `viewportClassName` (`flex [&>div]:m-auto` centres the login card). Native `<textarea>` fields cannot sit inside a `ScrollArea`; `Textarea` carries `.meiva-thin-scrollbar` (`globals.css`), the same thin rail.

The composer dock's Steps tab keeps the label `Steps <done>/<total>` in both
collapsed and expanded states, wraps the checklist's natural-language objective
above the list with no `"Goal"` prefix, and scrolls long lists inside a capped
`ScrollArea`. Collapsing the dock does not clear its live snapshot.

## Code blocks

`PythonCode`'s highlighter loading — the lazy import, its proactive warm-up
and prefetch triggers, and when tokenization runs — has its own node:
[Code blocks](code-blocks.md).

## Settings / Auth

- The Settings modal and its panels: [Settings modal](control-page-load.md). The host keeps no viewer preferences.
- **AuthGuard** (`components/auth/`) wraps all pages, showing a password login page when unauthenticated; `auth-context` shared via React Context; on mount `/api/auth/check` decides the session, keeping `status === "loading"` and retrying with backoff on transient restart/proxy errors (while failing closed on `{ authenticated: false }` or non-retryable `401`/`403`).
