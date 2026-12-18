# Agent Sidebar

The desktop rail and mobile drawer share one agent tree built from the host's
live roster (`live-tree.tsx`). The host follows recorded UUID links across
agents absent from the roster and returns the closest ancestor with a roster
row. The tree follows those links past any conversations hidden by the current
display setting. An agent whose chain reaches no visible row appears at the
root. Every rendered row opens its conversation. The header holds search and
the mobile drawer's close button.

## Footer icon row

The row sits in the sidebar's own compact band (rule and `py-1` around the 28px
icon row — 37px). Its rule is independent of the composer's and never aligned with
it by design; it neither shares the composer's band nor follows the composer's
height (user ruling 2026-11-01;
[Bottom rules](home-shell-chrome/bottom-rules.md)).

Below the list, one row of shortcuts in a fixed order: the Status chart and the
Settings modal trigger. Clicking Settings opens the floating Settings modal over
the active conversation without route navigation.

## Status popover

The chart icon at the head of the footer row opens the Status popover: a quick
status of the whole cluster, not a statistics report. Mirroring the Inspector
panel's split between point-in-time state and time-aggregated activity, the
popover separates its unwindowed state above from its windowed `Usage` section
below:

- **Point-in-time section** (above the rule, never governed by a window picker):
  Subscription balance cards (provider quota windows read from the node status).
- **Windowed `Usage` section** (below the rule, headed by `Usage` and its own
  `WindowSelect` offering `5m` / `1h` / `6h` / `24h` / `3d` / `7d` / `30d`): a
  2-column grid (at most two cards per row) covering `Tokens`, `Cache hit`,
  `Cost (API)`, `Cost (subscription)`, `OpenAI API`, `Anthropic API`, and
  `Google API`.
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
  `Mean look` and `Quiet-hours looking` (`LiveHostUsage.attention`; see the
  [attention README](../../../../../base/agents/inbox/attention/README.md)).
  These are facts beside the usage numbers, not a quota meter and not a reminder;
  the hourly report carries the same numbers to the agents subscribed to it.
  Usage and attention stat cards render without hover tooltips.

The popover reads the authenticated signed usage snapshot from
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

**Show hidden agents** is the one toggle in Settings → General → Display. It is
session state in the UI store (`showHiddenLiveAgents`) and defaults to off;
when on, the tree includes conversations the host's chat view marks hidden.
The operator's own Hide or Unhide decides; until there is one, an Agent born
hidden (`display_to_user` false at its birth, as a legacy directory import's
smoke tests and probes were) starts hidden. A hidden row's label renders at
reduced opacity. When the host grants it, the row's context menu (long-press on touch, right-click on desktop) offers **Hide**
or **Unhide** and **Mark unread**; a hidden conversation has an eye-off button
beside its title to unhide it.

An empty roster replaces the list with one explanatory line.

## Quiet defaults and state

The list is stably sorted by alias and status or activity changes never re-sort it. Each row renders as a compact inset Crisp Card pill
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
after the live snapshot arrives. The row renders the clock only when the
Agent's Host reports active schedules in the live roster. Clicking the clock
selects that Agent, closes the mobile drawer when present and focuses Schedules
in the Inspector. Receiving a machine schedule's work does not add a clock.
On the sidebar row itself, an unread conversation renders a pending visual —
a Sunset Orange (`--meiva-sunset-orange`, `#ED8755`) `2.5px × 14px` vertical bar
(`data-testid="attention-bar"`) positioned out of flow (`absolute right-[10px]`
against the `relative` `<li>`, whose `6px` horizontal padding places the bar
`4px` inside the pill's right edge with a `5.5px` gap from the `12px` trailing
content boundary). The pill stays non-positioned, keeping
`TreeGuides` visible. The list and row each contribute 6px of horizontal
padding, giving the pill a 12px inset on both sides and clearing the 10px
overlay scrollbar. The bar carries the specific `aria-label` and `title`
(an unread update, or a mark the reader set by hand), and it never changes the
seen position itself. The header carries no aggregate
([the decision](../../../../../docs/decisions/frontend/ui/2026-11-11-remove-inbox-and-counts.md)).

A live row's mark comes from the host's chat view (`chat_view.unread` and
`manual_unread_revision` on the live roster row). The host keeps one seen position
per conversation: for a host-owned agent the newest `agent_publications` id, for a
personal or external agent the newest `external_agent_replies` id that its MCP
`display_to_user` wrote. The browser moves it, marks a row unread and clears a
manual mark only through `POST /api/agents/{agent}/view` (`live-tree.tsx`,
`app/live-conversation`).
The sidebar and the [Inspector's Sub-Agents section](inspector/section-details/section-details.md)
render agent conversations through the same live row and hover card. UUID identifies
a row, and the alias and label form its title. Labels truncate on one line.
On fine pointers, hovering for 400 ms opens the read-only card
(`agent-hover-card.tsx`) with the full title, lifecycle status, harness, machine,
client name, relative `Active` time, model, reasoning effort and unread state
when available. Moving to another row within 300 ms opens that card immediately.
Leaving closes it, and coarse pointers suppress synthetic hover.
