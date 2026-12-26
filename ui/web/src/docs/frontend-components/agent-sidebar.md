# Agent Sidebar

The desktop rail and mobile drawer share one agent tree built from the host's
live roster (`live-tree.tsx`). The host follows recorded UUID links across
agents absent from the roster and returns the closest ancestor with a roster
row. Which Agent is above which is the
[effective parent](../../../../../docs/conventions/architecture/vocabulary.md#parent-birth-record-and-the-users-nesting):
the birth record unless the user nested the Agent elsewhere. The tree follows those links past any hidden conversation, so its children
stay under the nearest visible ancestor. An agent whose chain reaches no visible
row appears at the root. Every rendered row opens its conversation. The header holds search, the
icon-only new-agent trigger (`+`, `aria-label="New agent"`, using the same
quiet monochrome `SidebarIconButton` styling with no active highlight), the
desktop collapse button, and the mobile drawer's close button. Clicking `+`
pushes the address `?new=1` (see `ui/web/src/docs/frontend-state/navigation-history.md`) and
opens the minimalist `New Agent` creation view in the center pane
(`ui/web/src/components/new-agent/`) with direct 1-click inline selectors for
`Machine`, `Harness`, `Model`, and `Effort`, an optional single-line `Label`
input, and a primary `Create` button backed by `GET /api/agents/create-options`
and `POST /api/agents`. On success, the new agent opens
directly in its conversation view.

## Footer icon row

The row sits in the sidebar's own compact band (rule and `py-1` around the 28px
icon row — 37px). Its rule is independent of the composer's and never aligned with
it by design; it neither shares the composer's band nor follows the composer's
height ([Bottom rules](home-shell-chrome/bottom-rules.md)).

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
  Subscription balance cards (provider quota windows read from the node status),
  and, only when the hosts run different releases, one line naming each host's release.
- **Windowed `Usage` section** (below the rule, headed by `Usage` and its own
  `WindowSelect` offering `5m` / `1h` / `6h` / `24h` / `3d` / `7d` / `30d`): a
  2-column grid (at most two cards per row) covering `Active Agents`, `Tokens`,
  `Cache hit`, `Cost (API)`, `Cost (subscription)`, `OpenAI API`, `Anthropic API`, and
  `Google API`.
  The two cost cards are the same disjoint split the Inspector shows, by the
  billing mode of the harness that ran each call: `Cost (API)` is the fee the
  account is billed (subscription harnesses excluded, so monthly API credit
  consumption stays distinct from subscription quotas) and `Cost (subscription)`
  the list value those harnesses covered — consumed quota, not money owed. Both
  cards always render, `$0.00` included: the pair is a
  statement about two billing modes, and dropping a zero half would make it read
  as the single total it replaced. The Inspector keeps the opposite rule (a zero
  block disappears) because there each block is a claim about one agent's spend.
  Below the grid, under `Your attention`, a second 2-column grid shows the
  user's own attention over the same window: `Switches`, `Glances`,
  `Mean look` and `Quiet-hours looking` (`LiveHostUsage.attention`; see the
  [attention README](../../../../../meiva_meta_harness/domain/inbox/attention/README.md)).
  These are facts beside the usage numbers, not a quota meter and not a reminder;
  the hourly report carries the same numbers to the agents subscribed to it.
  Usage and attention stat cards render without hover tooltips.

The popover reads the authenticated signed usage snapshot from
`/api/status/usage`. Its seven windows end at the displayed snapshot time, and
changing the window applies only to the open application. `Active Agents` leads the
grid (`status-host-activity`): the distinct agents, across the responding Hosts,
with a turn that started or ended inside the window. It is a windowed count, **not**
live `active` liveness (see the [canonical liveness vocabulary](../../../../../docs/conventions/architecture/vocabulary.md#agent-liveness-and-descendant-vocabulary)). The cards distinguish an
observed zero from a missing metric. **Balances** reads `/api/status/balances`
when the popover opens, when the window gets focus again, and when the Agent list stream says that a
Host stored a new reading. Opening or polling within thirty minutes returns cached readings without
triggering external provider probes; a manual refresh button (`POST /api/status/balances/refresh`) in
the **Balances** header lets the user request a refresh on demand, still guarded by backend
singleflight, a one-minute manual cooldown, and any active upstream rate-limit cooldown. The Host
reads stored local balance
samples and pulls the enrolled Hosts' samples on demand using the Fleet's Pure
Pull deadline. Cards name the provider, never the reporting Host. When several accounts use the
same provider, configured aliases appear in the titles and generated account
keys stay internal. Each quota window is a pacing meter (after Claude's usage
page): the label line writes both the used and remaining percentage, the fill
is the used share, and a thin vertical tick marks how much of the window's time
has passed, so a fill ahead of the tick means the quota is being spent faster
than the clock. The tick is derived only from the window's exact duration and
its next reset, and is left out when either is missing or the reset has passed
or lies more than one window away; it is never estimated. The reset countdown
sits under the meter. The card marks the last measured percentage stale at its
freshness or reset deadline and shows missing readings as unavailable. The Usage
and Attention sections show the unavailable Hosts for partial reads. Changing
the Usage window leaves the subscription quotas intact; while the new window
loads, every Usage and attention value cell shows the spinner and the `Status`
heading shows none, so one load never spins twice. A load moves nothing: the
spinner sits in the value's own line box, and the last snapshot keeps the notice
lines in place until the new one arrives. `Attention history is unavailable.`
appears only after a read has settled without attention, inside the space the
attention grid occupies. Opening the popover focuses the panel rather than
the window picker, and the picker's ring follows keyboard focus only, so a
pointer pick leaves no ring behind.
**Your attention** reads the attention summary merged from the current responding Hosts from `LiveHostUsage.attention`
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

A hidden conversation is in neither the tree nor the search. The user's own Hide
or Unhide decides; until there is one, an Agent born hidden (`display_to_user`
false at its birth, as a legacy directory import's smoke tests and probes were)
starts hidden. A hidden Agent has nothing unread: a new message for the user, a
new question or **Mark unread** shows it, and it stays shown after the user reads
or answers. **Hide** always succeeds and marks everything read. An open question
stays open and its asker keeps waiting; it does not show the Agent again, and it
is left out of notifications while the Agent is hidden.

An Agent born hidden that another Agent created has no row until it is shown: it
counts among its parent's hidden workers. Once shown it has its own row and leaves
that count. An Agent born shown keeps its roster entry when the user hides it,
marked hidden, so that it and its own hidden workers stay in its ancestors'
activity.

To find a hidden Agent again, open its address (`?agent_id=<alias or UUID>`): the
roster lists the Agent being opened, and the eye-off button beside its title
unhides it. `meiva agents ls` lists hidden Agents with `visible` set to `no`.

Every live row's context menu (long-press on touch, right-click on desktop) offers
**Rename** (also triggered by double-click on desktop), and when the host grants
it, **Hide** and **Mark unread**.

A row on a Host also has **Nest under…**: a searchable list of the visible Agents,
except itself and those below it, and picking one nests it at once
(`POST /api/agents/{agent}/nest`, written by the Agent's own Host; an offline Host
fails the request). A nested row also has **Unnest**, which returns it to where it
was born. It stays offered while the nesting is ignored for closing a cycle.

The picker (`nest-dialog.tsx`) keeps one height, shrinking only with the window,
so filtering never moves it: the search field stays on top and the list scrolls
below it. Its rows are `AgentRow`s. The arrow keys move the highlighted row, which
scrolls into view, and Enter picks it.

## Inline rename

Renaming edits only the agent's custom label (`POST /api/agents/{agent}/label`)
directly inside the row's existing text slot: the `#<alias> · ` prefix stays
fixed in place while a borderless `<input>` inherits the exact font, line
height (`16px`), color, and row height (`min-h-5` / `min-h-6` on coarse
pointers) with zero padding, border, or focus ring, so entering and exiting
rename mode produces zero layout shift and no popping box. Inactive rows hold a
subtle hairline shadow (`.agent-row-pill-editing`) while editing. Focus moves
into the input inside `ContextMenuContent`'s `onCloseAutoFocus` (via
`requestAnimationFrame`) so Radix does not restore focus to the trigger and
immediately blur the editor. Submissions commit optimistically in `LiveChat`
(`optimistic-view.ts`) — held over rows from before the write and against
out-of-order responses — and roll back with a toast on failure. Pressing
`Enter` or blurring commits trimmed text (empty string clears the custom label;
control characters and labels longer than 256 code points are rejected);
`Escape` cancels without saving, and IME composition (`isComposing`) is ignored
until committed.

An empty roster replaces the list with one explanatory line.

## Quiet defaults and state

Siblings are sorted by alias, highest first, at every level of the tree and in the search results; Agents without an alias follow, newest birth (the UUIDv7) first. Status or activity changes never re-sort the list. Each row renders as a compact inset Crisp Card pill
(`.agent-row-item` / `.agent-row-pill`) with softened charcoal active text
(`#3B3B3B` light / `#E2E4E8` dark at `font-weight: 450`) and readable mid-gray
idle text (`#525252` light / `#A8ABB0` dark). The row (`AgentRow` and `AgentRowName`,
`components/agents/agent-row.tsx`) is also the Descendants tree's; a change to it changes both. A `working` agent's title keeps its normal row color and weight; the working ring
(`WorkingRing`, `components/ui/working-ring.tsx`) lights in a 12px slot at the
row's right edge, left of the attention bar. Every row reserves that slot,
working or not, so starting or stopping work moves neither the title, the
activity icons nor the bar, and the rings of all working rows share one column. **`WorkingRing` strictly means `working`** (foreground streaming LLM output, streaming a tool call, or executing a foreground tool call) across the Timeline, Sidebar, and composer dock; `active && !working` (held schedules, background commands/tasks, or active descendants) never spins the ring and is shown via the schedule/background/descendant indicators and the `Active` state label. Every ring locks its CSS animation `startTime` to `0`,
so all rings on the page turn in phase, and under reduced motion it breathes in
place instead of turning. `unavailable` (offline/unreachable) agents show no ring and report their unavailable
state in the hover peek card's status slot (never collapsed to `idle`). A cloud agent, which no host can observe, shows `Last contact 5m ago` there from `last_seen_at`. Positive active shell, hidden
descendant, and schedule activity renders left-to-right as SquareTerminal, Bot, and
Clock icons, packed flush right against the working slot in up to three shared
trailing slots. Only active indicators render (no empty spacer cells); every shown
icon — button or non-interactive span — sits in the same 20px cell (24px on coarse
pointers), so the trailing icons align right across rows while the working ring
keeps its own fixed column. A row with none of the three renders no activity cells. Each top-level pill has
6px of leading padding (plus descendant indent) and 6px (`pr-1.5`) of trailing
padding after the working slot. The attention mark (`AttentionMark`) is absolutely
placed right of the ring, so it shifts nothing whether or not it shows.
Domain truth and UI visibility projection are strictly separate layers ([canonical vocabulary](../../../../../docs/conventions/architecture/vocabulary.md#domain-truth-vs-ui-visibility-projection)). The `Bot` badge shows the Host's **`active_descendants_count`** from 1 up as a corner badge inside its cell (backed by the row's background so it reads over the icon), so the count never widens the cell. It counts every active descendant at any depth, visible child rows and hidden or harness-internal ones alike, and the composer dock shows the same number for the Agent. Background Shells and Schedules cover only what the row's Agent started itself, as the dock's tabs do. They render icon-only and keep their exact counts in hover/accessibility labels (`title`, `aria-label`, `sr-only`).
They select the agent and open the composer dock on the matching tab, once
the live snapshot has it. The row renders the clock only when the
Agent's Host reports active schedules in the live roster. On fine pointers,
the activity icons share the row's 400 ms hover delay and 300 ms warm window.
SquareTerminal represents actual background shells only. A row with unlisted
background work and no shells uses a static Hourglass in the same slot. It
opens a read-only explanation on hover and has no associated dock action.
The Bot previews the active children. The Clock marks paused or failing
schedules with a small red dot. Its preview and the dock use the same rows,
identifying Host or the responsible harness alongside the name. A schedule's
own ring marks a running script. Its agent's working slot remains independent.
A launch time comes only from `next_launch_at`. An observation with no known
trigger reads `observed`, with its `expires_at` explicitly labeled as expiry.
Clicking the clock
selects that Agent, closes the mobile drawer when present and opens the dock on
Schedules. Receiving a machine schedule's work does not add a clock.
On the sidebar row itself, a pending visual in Sunset Orange
(`--meiva-sunset-orange`, `#ED8755`) says why the row asks for the user: an open
question renders a drawn `6px × 10px` question mark with the bar's round ends, on the bar's axis
(`data-testid="attention-question"`), and otherwise an unread conversation renders a `2.5px × 14px` vertical bar
(`data-testid="attention-bar"`). A row never shows both. Either mark is positioned
out of flow (`absolute` against the `relative` `.agent-row-item`), in the `18px`
between the `12px` working slot and the row edge: the slot's `8px` margin, the
pill's `6px` trailing padding and the item's `4px`. The pill stays non-positioned,
keeping `TreeGuides` visible. The list itself adds no horizontal padding, so each
row's `4px` inset puts the pill flush near the sidebar edges while keeping the card
shadow intact and the working slot clear of the 10px overlay scrollbar. The mark carries the specific `aria-label` and `title`
(a question waiting for an answer, an unread message, or a mark the reader set by
hand), and it never changes the seen position itself. The header carries no aggregate
([the decision](../../../../../docs/decisions/frontend/ui/2026-11-11-remove-inbox-and-counts.md)).

A live row's mark comes from the host's chat view (`chat_view.unread`,
`manual_unread_revision` and `has_open_question` on the live roster row). Reading
the conversation ends `unread` but not `has_open_question`: only an answer or a
close does. The host keeps one seen position
per conversation: for a host-owned agent the newest `agent_publications` id, for a
personal or external agent the newest `external_agent_replies` id that its MCP
`display_to_user` wrote. The browser moves it, marks a row unread and clears a
manual mark only through `POST /api/agents/{agent}/view` (`live-tree.tsx`,
`app/live-conversation`).
The [composer dock](../frontend-state/shared-context/questions.md) shows the active descendants as a
tree: **active descendants only**, never idle or off ones
([canonical vocabulary](../../../../../docs/conventions/architecture/vocabulary.md#domain-truth-vs-ui-visibility-projection)).
Agents with a sidebar row of their own nest as the sidebar nests them; each row then lists its hidden
and harness-internal descendants by `parent_id`.
UUID identifies a row, and the alias and
label form its title. Labels truncate on one line.
On fine pointers, hovering for 400 ms opens the read-only card
(`agent-hover-card.tsx`) with the full title, summary liveness status (`Working`, `Active`, `Idle`, `Unavailable`, or a cloud agent's last contact), harness, machine,
client name, relative `Active` time of a worker, model and reasoning effort values (without
redundant `Model`/`Effort` label prefixes), and the row mark's reason
when there is one. Moving to another row within 300 ms opens that card immediately.
Leaving closes it, and coarse pointers suppress synthetic hover.
