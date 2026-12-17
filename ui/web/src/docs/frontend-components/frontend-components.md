# Frontend Components

## Conversation View (`app/page.tsx`)

Three layers: `HomePage` (read-only toast) → `HomeShell` (`useAgents`, activeId, lifecycle actions) → `HomeContent` (in `AgentEventStreamProvider`, with `useRuntimeTimeline`/`useTokenUsage`/`usePendingMessages`). `HomeLayout` mounts after breakpoint settlement, adds draggable Agent Tree/Inspector splits with isolated desktop/compact autosave keys, and keeps phone overlays.

`HomeContent` keeps a failed timeline read visible with the original error and
manual Retry after automatic retries finish. A cold failure stays an error;
a failed refresh keeps loaded messages visible. Retry is disabled during the
read. `useRuntimeTimeline` exposes the query error and refetch action without replacing
the cache or changing global retries. Separately retained checkpoint history
does not enter the live conversation through this surface.

Node Chat keeps inbox turn outcomes in its runtime data. The conversation shows
accepted messages and replies with delivery, reading, or Stop feedback when it
affects the operator. The composer stays clear of routine turn status labels.
An operator message whose submission to the harness failed has an error icon
beside its bubble with a resend prompt on hover or activation.

- **AgentSidebar** — one header row of icons over the list, with display settings and creation behind popovers: [Agent Sidebar](agent-sidebar.md).
- **TimelineView** (`components/timeline/`) — the conversation timeline renderer; item kinds, dividers, cross-compact paging and deep collapse have their own node: [Timeline View](timeline-view/timeline-view.md).
- **Composer** — message input (file upload, content blocks, multimodal image_url, quotes); `disabled|idle|busy` states; busy reveals Stop (observes the agent's native work, then cancels it). The Send button spins during the HTTP request. A fresh durable HTTP receipt restores the button and presents unclaimed input as pending while the pending queue and V2 timeline reconcile. An early queue read for the submitted input waits for the receipt before showing its row. Server reads and live drafts take over the dock row by browser send ID or inbound ID. In Host Chat, unclaimed operator inputs stay in the dock with their quotes and granted attachment previews until the same timeline read shows them claimed. On failure or unconfirmed delivery, the editable draft, quote, attachments, and idempotency key (`clientMessageId`) remain intact for direct retry. One logical submit owns one client message id across timeout/retry and tab persistence; editing the content or attachments starts a new logical submission; storage failures degrade to an in-memory identity instead of blocking send cleanup. `busy` unions `status='running'` with the SSE turn-in-progress signal. The in-flight window never flips the textarea to `readOnly`/`disabled`: on Android that tears down the IME connection, so the next voice-input or paste commit is lost silently (user report 2026-10-19). Submission and attachments are gated instead, and a successful send clears the box only while it still holds exactly what was sent. Enter sends and Shift+Enter breaks the line here and in every other send-type field: [Enter sends](enter-to-send.md).

The Composer reads drafts and submit attempts directly from `conversation/composer-session.ts`,
which owns the browser session storage and its single in-memory fallback. JSX
rows, attachment presentation and keyboard handling stay in `composer-helpers.tsx`.

- **InspectorPanel** — the selected agent's current state and window statistics are read independently, only while open, and never on hover or selection. Each section loads, fails and retries on its own, renders nothing when empty, and its payload must match the selected agent/window before it shows; matching data survives a refresh failure quietly; cold failures render `InlineError`. Sections (run link → Cost + Activity → the runtime sections), the responsive close surfaces, and the per-agent retention and refresh ownership are in [Inspector Panel](inspector/inspector.md) and [reads and refresh](inspector/queries-and-refresh.md). The Inspector's Context gauge opens **ContextBreakdown** (`context-breakdown.tsx`, #650) — code-split until expansion while the live `ContextMeter` (`w-32` comfortable width) stays in the panel — and the same body renders as a card on the run page (the composer carries no context meter; user ruling 2026-11-01): [Context breakdown presentation](context-breakdown.md).
- **HeaderBar** / **ConnectionNotice** / **PendingStrip** — current-agent title, the PanelLeft sidebar toggle (carrying the active critical and error alert count, or a grey "?" when Grafana is unreachable, while the sidebar is collapsed, nothing at zero) and, on desktop with an agent, the PanelRight context toggle; neither the composer nor Display settings carries a Details mode toggle (settled and live turns open their items the same way, only agent text output expanded; user rulings 2026-11-01 and 2026-11-20); the floating SSE connection notice below HeaderBar (`top-[52px] z-30`, escalating after 15s sustained disconnect); the strip lists only user-originated queued messages — an agent message, a watcher / shell / schedule wake or a system note never appears (the gateway stamps each row's `sender`, a closed category of its `source` tag, so the frontend selects without parsing tags) — and hides messages the timeline already shows (an external-harness chat stays in the pending list until the provider confirms it). There is no React updating component/state: update hints reload through the always-up Gate, which solely renders maintenance. **CopyButton** (`copy-button.tsx` + `lib/clipboard.ts`)—corner copy for a code block whose surface offers it (the timeline's tool-call and tool-output blocks turn it off); `execCommand` fallback when Clipboard API fails.
- **SpawnButton** — cross-machine placement, model and effort selection, mounted in the create popover and the empty-roster CTA; placement and selected-agent reason: [Creation Availability](creation-availability/creation-availability.md).

Alerts boundary: [Alerts](alert-classes.md).

Plugin status cards use full-width rows: primary `value`, secondary `detail`,
both wrap and preserve line breaks. No provider parsing. The sidebar popover
fits the viewport and scrolls within available height; empty/error/stale states
and update-age tooltips remain.

## Home shell chrome

The three columns' title bars, bottom rules, and edge-pinned controls:
[Home shell chrome](home-shell-chrome/home-shell-chrome.md).

## Scrolling

Every scrollable region renders through `components/ui/scroll-area.tsx` (`ScrollArea`): the native OS scrollbar is hidden and a thin overlay thumb fades in on hover or scroll and out after 800 ms, without taking layout width. No component writes `overflow-y-auto` / `overflow-auto` by hand; a capped list or popover sets `viewportClassName="max-h-..."` on the `ScrollArea` instead and the surrounding box clips (`OVERFLOW_HIDDEN`), so it hugs short content and scrolls past the cap. `viewportId` stamps an `id` on the real scroller (the Control and Insights pages' `useSettledAnchorScroll` and scroll-spy look it up), `viewportRef` and `viewportTestId` reach it too, and `showHorizontalScrollbar` adds a horizontal thumb for code or log boxes, and `showVerticalScrollbar={false}` with it makes a horizontal-only region (Markdown code blocks, tables, display formulas, Mermaid SVG, the file viewer, `Table`, the file-tab strip): Radix then clips the vertical axis, so wheel and touch gestures pass through to the enclosing `ScrollArea`, which still wakes its own thumb because the input handlers only count viewports that carry `data-scroll-y`. A horizontal region also observes its content wrapper's child, because globals.css pins the wrapper to the viewport width and only that inner element widens as a line streams in; give the child `w-max min-w-full` so its padding survives the scroll. Radix's content wrapper is forced to `display: block`, so children cannot size themselves with `h-full` against it: give a fixed-height child an explicit height, or stretch the wrapper from `viewportClassName` (`flex [&>div]:m-auto` centres the login card). Native `<textarea>` fields cannot sit inside a `ScrollArea`; `Textarea` carries `.meiva-thin-scrollbar` (`globals.css`), the same thin rail.

The composer's Steps panel starts expanded and can be toggled like the Question panel.
Long lists use a capped `ScrollArea`; collapsing the panel does not clear its live snapshot.

## Code blocks

`PythonCode`'s highlighter loading — the lazy import, its proactive warm-up
and prefetch triggers, and when tokenization runs — has its own node:
[Code blocks](code-blocks.md).

## Settings / Auth

- Control page routing see [Data Flow](../frontend-data-flow/frontend-data-flow.md) hooks (`useUserSettings`, etc.); `/control/display` goes through the server-side `user_settings` table.
- **AuthGuard** (`components/auth/`) wraps all pages, showing a login page when unauthenticated; `auth-context` shared via React Context; on mount, only when the URL fragment carries a one-time `#ticket=` login link, it lazily loads `lib/auth/login-ticket.ts` (kept out of the first-load bundle), which clears the fragment before posting the ticket; `/api/auth/check` then decides, and a refused link leaves the login form (the web login password still works).
