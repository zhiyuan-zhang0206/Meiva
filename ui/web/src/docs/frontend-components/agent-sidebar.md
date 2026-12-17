# Agent Sidebar

The desktop rail and mobile drawer share one agent tree. The header holds
search, create, and close. The visible roster supplies the default rows and
lineage links through hidden ancestors. Opening a hidden conversation keeps
it hidden until the user unhides it or sends a message.

## Footer icon row

The row sits in the sidebar's own compact band (rule and `py-1` around the 28px
icon row — 37px). Its rule is independent of the composer's and never aligned with
it by design; it neither shares the composer's band nor follows the composer's
height (user ruling 2026-11-01;
[Bottom rules](home-shell-chrome/bottom-rules.md)).

Below the list, one row of shortcuts in a fixed order: the firing-alert bell
and the Settings modal trigger. Insights is merged into Settings → System → Status,
and FleetView was removed. Clicking Settings opens the floating
Settings modal over the active conversation without route navigation or SSE disconnect. The bell leads the
row because a standing cluster state outranks navigation (user 2026-10-21). Its
count covers active critical and error instances (30s poll of `GET /api/alerts/firing`).
The bell opens the matching Grafana Active notifications view in a new tab. It appears when
the count is positive or shows a grey "?" while Grafana cannot be reached
([Alerts boundary](alert-classes.md)). The
row leaves with the rail when it collapses; the signal then rides `HeaderBar`'s
restore button (desktop) or its menu button (phone drawer) instead of vanishing
([Home Shell Chrome](home-shell-chrome/home-shell-chrome.md)).

## Status popover

The chart icon at the head of the footer row opens the Status popover: a quick
status of the whole cluster, not a statistics report. Mirroring the Inspector
panel's split between point-in-time state and time-aggregated activity, the
popover separates its unwindowed state above from its windowed `Usage` section
below:

- **Point-in-time section** (above the rule, never governed by a window picker):
  Plugin-declared status cards (`contributions.ui.stats`,
  such as provider balances and subscription quota windows).
- **Windowed `Usage` section** (below the rule, headed by `Usage` and its own
  `WindowSelect` offering `5m` / `1h` / `6h` / `24h` / `3d` / `7d` / `30d`): a
  2-column grid (at most two cards per row) covering `Tokens`, `Cache hit`,
  `Cost (API)`, `Cost (subscription)`, `OpenAI API`, `Anthropic API`, and
  `Google API`.
  Active critical and error alerts appear on the footer bell badge (hidden at zero) and in
  Grafana itself; the popover carries no diagnostics (user ruling 2026-11-22).
  The two cost cards are the same disjoint split the Inspector shows, by the
  billing mode of the harness that ran each call: `Cost (API)` is the fee the
  account is billed (subscription harnesses excluded, so monthly API credit
  consumption stays distinct from subscription quotas) and `Cost (subscription)`
  the list value those harnesses covered — consumed quota, not money owed. Both
  cards always render, `$0.00` included (user ruling 2026-11-08): the pair is a
  statement about two billing modes, and dropping a zero half would make it read
  as the single total it replaced. The Inspector keeps the opposite rule (a zero
  block disappears) because there each block is a claim about one agent's spend.
  Below the grid, under `Your attention`, a second 2-column grid shows the
  user's own attention over the same window: `Switches`, `Glances`,
  `Mean look` and `Quiet-hours looking` (`StatsDashboard.attention`; see the
  [attention README](../../../../../base/agents/inbox/attention/README.md)).
  These are facts beside the usage numbers, not a quota meter and not a reminder;
  the hourly report carries the same numbers to the agents subscribed to it.
  Usage and attention stat cards render without hover tooltips.

In archived Chat, the same popover reads the authenticated signed usage snapshot from
`/api/status/usage`. Its seven windows end at the displayed snapshot time, and
changing the window applies only to the open application. Inside the token/cost grid,
`Active Agents` is shown (`status-host-activity`). The cards distinguish an
observed zero from a missing metric. **Balances** reads configured subscription
quotas through a separate authenticated Node route. It marks the last measured
percentage stale at its freshness or reset deadline and shows missing readings
as unavailable. Changing the Usage window leaves the subscription quotas intact.
**Your attention** reads the replicated attention summary from `LiveHostUsage.attention`
(falling back to unavailable only when the host omits `attention`), fed by
`FocusReporter` through `POST /api/attention/focus` and synced across hosts via
`host_db`. Retry is available when the usage snapshot cannot be read.

The popover clips (`overflow-hidden`) and its content sits in a `ScrollArea` whose
viewport is capped at the popover's available height, so a short panel hugs its
content and a tall one scrolls with the shared overlay scrollbar.

Keeping the panel behind the footer trigger means the closed sidebar spends no
height on numbers a reader checks occasionally (the old inline bar occupied a
row permanently).

## Hidden agents

**Show hidden agents** appears in Control → General and in Display settings.
The preference is stored as `display.show_hidden_agents` and defaults to off.
When enabled, the sidebar appends paginated directory reads filtered by
`display_to_user=false` to the visible roster. **Load more agents** advances the
hidden directory cursor. A search by label or ID queries the full directory.

Hidden rows and search results carry an eye-off icon. Unselected hidden rows
use reduced text opacity, and the hover card labels them **Hidden**. The row
menu offers **Hide** or **Unhide**, with **Undo** after a successful hide. A
hidden conversation has an eye-off button beside its title to unhide it.

When the visible roster is empty and the preference is off, the sidebar
opens the Settings modal directly to General (`display-sidebar`). When the enabled directory confirms the cluster has
no agents, the sidebar offers to create the first one.

## Create popover

The + opens the spawn form and mounts `SpawnButton` only while the popover is
open, so the machine / model / effort / harness pickers never cost the closed
sidebar a row. Desktop fine-pointer viewports render the multi-column table;
narrow viewports and coarse-pointer tablets (`useCoarsePointer()`) render the
stacked form (`layout="stack"`) so touch rows stay finger-sized and surface
unavailability reasons inline without relying on hover tooltips. The form itself is unchanged — placement, pricing and harness
gating stay with [Creation Availability](creation-availability/creation-availability.md).
An empty roster replaces the list with one explanatory line and a full-width
create button, because a bare + does not explain itself to someone who has
never spawned an agent.

## Quiet defaults and state

Collapsed hides the column entirely; the title bar's PanelLeft button restores
it. The list is stably sorted by agent ID descending and status or activity
changes never re-sort it. Each row renders as a compact inset Crisp Card pill
(`.agent-row-item` / `.agent-row-pill`) with softened charcoal active text
(`#3B3B3B` light / `#E2E4E8` dark at `font-weight: 450`) and readable mid-gray
idle text (`#525252` light / `#A8ABB0` dark). A running agent's title keeps its normal row color and weight; the working ring
(`WorkingRing`, `components/ui/working-ring.tsx`) lights in a 12px slot at the
row's right edge, right of the attention bar. Every row reserves that slot,
working or not, so starting or stopping work moves neither the title, the
activity icons nor the bar, and the rings of all working rows share one column. The same ring marks every working state: sidebar rows,
the timeline's Working header, the steps card's in-progress step and the
Inspector's running rows. Every ring locks its CSS animation `startTime` to `0`,
so all rings on the page turn in phase, and under reduced motion it breathes in
place instead of turning. Offline agents show no ring and report their offline
state in the hover peek card's status slot. Positive active shell, hidden
worker, and schedule activity renders left-to-right as SquareTerminal, Bot, and
Clock icons in the row's trailing controls. Every trailing icon sits in the same
20px cell, so each row's trailing icons line up on one grid whatever mix a row
shows. Each top-level pill has
10px of leading padding (plus descendant indent) and 6px (`pr-1.5`) of trailing
padding after the working slot. The attention bar is absolutely placed in the
slot's 12px leading margin (`ATTENTION_BAR_CLASS`), between the activity icons
and the ring, so it shifts nothing whether or not it shows.
Only Sub-Agents (`Bot`) displays its numeric count, from 1 up, as a corner badge inside its cell (backed by the row's background so it reads over the icon), so the count never widens the cell; Background Shells and Schedules render icon-only and keep their exact counts in hover/accessibility labels (`title`, `aria-label`, `sr-only`).
They select the agent, open the Inspector and focus the matching subsection
after the live snapshot arrives. Current Chat renders the clock only when the
Agent's Host reports active schedules in the live roster. Clicking the clock
selects that Agent, closes the mobile drawer when present and focuses Schedules
in the Inspector. Receiving a machine schedule's work does not add a clock.
Attention state is decided by `agentAttention`
(`lib/agents/agent-attention.ts`): on the sidebar row itself, both an unresolved
structured question and `has_unread_user_messages` render a unified pending visual —
a Sunset Orange (`--meiva-sunset-orange`, `#ED8755`) `2.5px × 14px` vertical bar
(`data-testid="attention-bar"`) positioned out of flow (`absolute right-[10px]`
against the `relative` `<li>`, whose `6px` horizontal padding places the bar
`4px` inside the pill's right edge with a `5.5px` gap from the `12px` trailing
content boundary). The pill stays non-positioned, keeping
`TreeGuides` visible. The list and row each contribute 6px of horizontal
padding, giving the pill a 12px inset on both sides and clearing the 10px
overlay scrollbar. While the runner is offline, the same bar turns red and names the offline state.
Recovery reveals the current attention state, including any read that occurred
during the outage. The bar itself never changes the seen position.
The bar carries the specific `aria-label` and `title` (`Question awaiting an answer`
outranking `Unread update from the agent`), and the hover card (`agent-hover-card.tsx`) still shows
the distinct question mark or orange dot icon. Attention is binary and does not represent open reply requests: the roster carries
`has_pending_question` and `has_unread_user_messages` (restored 2026-11-10,
superseding the 2026-11-07 removal; see
[the decision](../../../../../docs/decisions/frontend/ui/2026-11-10-restore-unread-dot.md)).
The header carries no aggregate either: the Inbox page and the summed red dot were removed
([the decision](../../../../../docs/decisions/frontend/ui/2026-11-11-remove-inbox-and-counts.md)),
so a pending question shows only on its agent's row and in the question bar above that
agent's composer.
The hover card names the same state with the same mark.

What the dot means is one number per agent: the **seen position**, the newest delivery
id (`agent_publications.id`) the reader has seen, stored on the server
(`agent_publication_seen`, monotonic, never per record). Unread is "a delivery lies past it".
Once the conversation has opened at its reading position in a visible page, its
fetched deliveries count as seen. Deliveries arriving while it stays open and
visible are seen on arrival. A hidden page sees nothing, and its return starts a new
look. The open, visible agent is `readingAgentId` in the UI store, so its row shows no
dot at all and a delivery arriving under the reader's eyes never lights it up.
A question still shows.

`useSeenPosition` (`lib/context/use-seen-position.ts`) runs each look: it waits for a
user-messages feed fetched since the look began, keeps the cursor that feed carried
(`seen_id`, the position on entry), and asks the timeline to reveal the first delivery
past it (`TimelineView` `reveal`). The timeline uses its
[unread placement](timeline-view/sticky-scroll.md) on entry. When the delivery
is outside the loaded rows, the feed hook looks for it in up to five older
pages and otherwise uses the oldest unseen item it has. Once opening placement
is visible, the hook advances to the highest delivery ID from the page's
feed. The feed and write use the same identity from an authorized card.
A Node roster requires a UUID. The current PostgreSQL gateway uses the
agent's numeric ID. A failed advance is
retried after 1 s, 3 s and 9 s, then waits for the next trigger (a newer record or a
refetched feed).
Rows keep timestamps in the hover card. Labels truncate with a single-line
ellipsis (`truncate`) so long names and deep
tree indents never wrap or vary row height. On fine pointers (`!useCoarsePointer()`),
hovering a row for 400 ms opens a read-only peek card (`agent-hover-card.tsx`) to
the right of the sidebar with the full untruncated `#ID · label`, lifecycle status,
harness, machine, the `Model` and `Effort` the agent's calls actually run with
(each on its own row, resolved from the roster: the agent's pin, else the model's
own default, else the selection a subscription harness settled at launch — a
sub-catalog model id a harness brought keeps its own name), relative `Active` and
`Spawned` timestamps, and any active lineage or anomaly signals; moving to another row within a 300 ms warm-up window
switches the card immediately (0 ms), and leaving closes it at once (coarse
pointers suppress synthetic hover tooltips). Rows can be renamed inline either by
double-clicking the label or by choosing `Rename` from the context menu (long-press
on touch, right-click on desktop).
`Restart` is one click with a fixed message and no config: the frontend cannot change an agent's
harness, model or effort on restart. It is offered on a Meiva-harness row at any status and on an
external-harness row only while idle, the same rule the gateway enforces (409 otherwise). A harness
switch comes from the agent itself (`meiva.self.restart`) or from operators (restart API / CLI).
Status arrives over SSE. Every home entry expands the rail once: the one-time
reset lives in `HomeShell` (which survives layout-frame switches while the
sidebar remounts) and waits for the persisted settings, so a cold load with
`collapsed=true` still expands.
