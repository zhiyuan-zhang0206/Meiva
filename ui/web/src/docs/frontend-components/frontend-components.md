# Frontend Components

## Conversation View (`app/page.tsx`)

The route (`app/page.tsx`) is the composition root: `HomePageRoot` reports the presented agent to `FocusReporter`, and `HomePageWiring` reads the live chat view (`useLiveChatView`), the conversation selection (`useConversationSelection`), the breakpoint and the context panel state once, then hands them as values to `HomePageView` (`app/home-view.tsx`), which renders from its props alone. `HomeLayout` mounts after breakpoint settlement, adds draggable Agent Tree/Context splits with isolated desktop/compact autosave keys, and keeps phone overlays.

A failed live roster read shows an inline error with Retry; a selected address with no live conversation reports that the conversation is unavailable.

Node Chat keeps inbox turn outcomes in its runtime data. The conversation shows
accepted messages and replies with delivery, reading, or Stop feedback when it
affects the operator. The composer stays clear of routine turn status labels.
An operator message whose submission to the harness failed has an error icon
beside its bubble with a resend prompt on hover or activation.

- **AgentSidebar** — one header row of icons over the list, with display settings and creation behind popovers: [Agent Sidebar](agent-sidebar.md).
- **TimelineView** (`components/timeline/`) — the conversation timeline renderer; item kinds, dividers, cross-compact paging and deep collapse have their own node: [Timeline View](timeline-view/timeline-view.md).
- **Composer** — message input (file upload, content blocks, multimodal image_url, quotes); `disabled|idle|busy` states; busy reveals Stop (observes the agent's native work, then cancels it). A compact Steer / Queue toggle next to Send chooses whether the message only queues or also flushes all pending messages together into the running turn at its next tool-call boundary; every message is appended to the pending queue in arrival order. The browser remembers the last choice, and a queue message still waiting shows as queued in the timeline until it is picked up. The Send button spins during the HTTP request. A fresh durable HTTP receipt restores the button and presents unclaimed input as pending while the pending queue and the live timeline reconcile. An early queue read for the submitted input waits for the receipt before showing its row. Server reads and live drafts take over the dock row by browser send ID or inbound ID. In Host Chat, unclaimed operator inputs stay in the dock with their quotes and granted attachment previews until the same timeline read shows them claimed. On failure or unconfirmed delivery, the editable draft, quote, attachments, and idempotency key (`clientMessageId`) remain intact for direct retry. One logical submit owns one client message id across timeout/retry and tab persistence; editing the content or attachments starts a new logical submission; storage failures degrade to an in-memory identity instead of blocking send cleanup. `busy` follows the live conversation's `canStop`. The in-flight window never flips the textarea to `readOnly`/`disabled`: on Android that tears down the IME connection, so the next voice-input or paste commit is lost silently (user report 2026-10-19). Submission and attachments are gated instead, and a successful send clears the box only while it still holds exactly what was sent. Enter sends and Shift+Enter breaks the line here and in every other send-type field: [Enter sends](enter-to-send.md).

The Composer reads drafts and submit attempts directly from `conversation/composer-session.ts`,
which owns the browser session storage and its single in-memory fallback. JSX
rows, attachment presentation and keyboard handling stay in `composer-helpers.tsx`.

- **Inspector** — the selected agent's current state and window statistics, shown in the context panel's Inspector mode. Each section loads, fails and retries on its own, renders nothing when empty, and its payload must match the selected agent/window before it shows; matching data survives a refresh failure quietly; cold failures render `InlineError`. Sections and their refresh ownership are in [Inspector Panel](inspector/inspector.md) and [reads and refresh](inspector/queries-and-refresh.md).
- **HeaderBar** / **PendingStrip** — current-agent title, the phone menu button that opens the sidebar and, on desktop with an agent, the PanelRight context toggle pinned to the bar's right edge; neither the composer nor Display settings carries a Details mode toggle (settled and live turns open their items the same way, only agent text output expanded; user rulings 2026-11-01 and 2026-11-20); the strip lists only user-originated queued messages and hides messages the timeline already shows. **CopyButton** (`copy-button.tsx` + `lib/clipboard.ts`)—corner copy for a code block whose surface offers it (the timeline's tool-call and tool-output blocks turn it off); `execCommand` fallback when Clipboard API fails.
Model, effort and harness names: [Model presentation](model-presentation.md).

Plugin status cards use full-width rows: primary `value`, secondary `detail`,
both wrap and preserve line breaks. No provider parsing. The sidebar popover
fits the viewport and scrolls within available height; empty/error/stale states
and update-age tooltips remain.

## Home shell chrome

The three columns' title bars, bottom rules, and edge-pinned controls:
[Home shell chrome](home-shell-chrome/home-shell-chrome.md).

## Scrolling

Every scrollable region renders through `components/ui/scroll-area.tsx` (`ScrollArea`): the native OS scrollbar is hidden and a thin overlay thumb fades in on hover or scroll and out after 800 ms, without taking layout width. No component writes `overflow-y-auto` / `overflow-auto` by hand; a capped list or popover sets `viewportClassName="max-h-..."` on the `ScrollArea` instead and the surrounding box clips (`OVERFLOW_HIDDEN`), so it hugs short content and scrolls past the cap. `viewportId` stamps an `id` on the real scroller (the Control and Insights pages' `useSettledAnchorScroll` and scroll-spy look it up), `viewportRef` and `viewportTestId` reach it too, and `showHorizontalScrollbar` adds a horizontal thumb for code or log boxes, and `showVerticalScrollbar={false}` with it makes a horizontal-only region (Markdown code blocks, tables, display formulas, Mermaid SVG, the file viewer, `Table`, the file-tab strip): Radix then clips the vertical axis, so wheel and touch gestures pass through to the enclosing `ScrollArea`, which still wakes its own thumb because the input handlers only count viewports that carry `data-scroll-y`. A horizontal region also observes its content wrapper's child, because globals.css pins the wrapper to the viewport width and only that inner element widens as a line streams in; give the child `w-max min-w-full` so its padding survives the scroll. Radix's content wrapper is forced to `display: block`, so children cannot size themselves with `h-full` against it: give a fixed-height child an explicit height, or stretch the wrapper from `viewportClassName` (`flex [&>div]:m-auto` centres the login card). Native `<textarea>` fields cannot sit inside a `ScrollArea`; `Textarea` carries `.meiva-thin-scrollbar` (`globals.css`), the same thin rail.

The composer's Steps panel is headed by the checklist's natural-language goal, starts
expanded and can be toggled like the Question panel. Long lists use a capped `ScrollArea`;
collapsing the panel does not clear its live snapshot.

## Code blocks

`PythonCode`'s highlighter loading — the lazy import, its proactive warm-up
and prefetch triggers, and when tokenization runs — has its own node:
[Code blocks](code-blocks.md).

## Settings / Auth

- The Settings modal and its panels: [Settings modal](control-page-load.md). The host keeps no viewer preferences; the one Display toggle (show hidden agents) is session state in the store.
- **AuthGuard** (`components/auth/`) wraps all pages, showing a password login page when unauthenticated; `auth-context` shared via React Context; on mount `/api/auth/check` decides the session.
