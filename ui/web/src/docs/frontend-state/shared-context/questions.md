# Unified dock and questions above the composer

`UnifiedComposerDock` (`components/conversation/dock/unified-composer-dock.tsx`)
replaces the separate stacked `AgentStepsCard`, `PendingStrip`, and
`QuestionPanel` cards with one upward-expanding dock anchored directly above
the untouched `Composer`. It is an in-flow card resting flat on the
composer's top rule (open bottom edge, no drop shadow) whenever any tab is
active and returns `null` when an agent has no open questions, steps,
background shells, schedules, active descendants, or pending user
messages. Its height, open panel included, is part of the bottom dock the
timeline measures: the timeline keeps the last reply above it, opening a panel
lifts a reader on the tail, and closing one brings the messages back down
(see [Sending and the bottom edge](../../frontend-components/timeline-view/send-anchor.md)).
A tab shows the selected gray pill and `aria-selected` only while its panel is
open; a collapsed bar has no selected tab. The
composer dock slot sits at `z-30` above an isolated
`TimelineView` (`z-0`, `ScrollToBottomButton` at `z-20`) so the arrow never
intercepts clicks on the collapsed bar.

Tabs appear in fixed order with static, monochrome icons and text (no spinning
indicators or warning/accent colors in the dock bar):

1. **Questions** (`CircleHelp`) — hidden when count is 0. A failed
   pending-questions read stays silent (Tier 0 in
   [Error states](../../frontend-components/error-states.md)): it keeps any
   cached questions and never opens an empty tab or shows a load-failure notice.
   When open questions transition `0 -> >0`, the dock selects `Questions` and
   expands unless the user explicitly collapsed questions for that agent, while
   keeping `Steps` and other active tabs one click away.
2. **Steps** (`ListChecks`) — always shows `Steps <done>/<total>` in both
   collapsed and expanded states. The multi-line objective renders above the
   steps list with no `"Goal"` prefix, full wrapping, and compact padding.
3. **Background Shells** (`SquareTerminal`) — each shell shows its command,
   source (Host or harness), and elapsed time when known. Other background work
   has a static hourglass in the sidebar and the descendants tree.
4. **Descendants** (`Bot`) — the tree of active descendants
   (`components/agents/descendant-tree.tsx`), with the sidebar's rows.
5. **Schedules** (`Clock`) — each row shows its name, source, status and any
   pause or error reason. A known trigger and next launch are distinct from the
   observation expiry. An observation alone has no implied launch time.

The three activity tabs take their icon, name and order from the sidebar row's
icons (`AGENT_ACTIVITIES`), show an icon and a count, and are there only while
they have something to show. Shells and schedules are the Agent's own; what a
descendant started counts on that descendant's row of the tree. A harness's own
sub-agent has no conversation to open, so the hover card of its row lists the names
of its shells and schedules; a touch screen shows only the icons. This is the one
place that lists an Agent's activity: the sidebar's activity icons, and those of
a row in the tree, select that Agent and open the dock on the matching tab. In a
dock narrower than 28rem with more than two tabs, the other tabs drop their names
too, so that all tabs fit on one line, and the question actions take a line of
their own above them.

6. **Pending** (`MessageSquareMore`, never `Clock`) — always last and hidden
   when 0; read-only list preserving quote previews, file chips, and host image
   thumbnails with no Cancel button. A message that newly joins the queue
   opens a collapsed dock on `Pending`. Messages already queued when the
   conversation loads do not, a manual collapse holds until another message
   arrives, and an open panel is never switched away. A dock opened this way
   collapses again when the queue drains, unless the user has since used the
   toggle or a tab, or a question has opened it.

### Returning to an Agent

The dock of each Agent stands as it was left, after a switch to another Agent and
after a reload ([where it is kept](../scroll-memory.md#what-a-tab-keeps-per-agent)):
open on the same tab, or closed. What happened in between still counts:

- A question asked in between opens the dock on Questions, unless the reader had
  closed the dock on Questions. The questions they left behind do not open it again.
- A dock that a queued message had opened closes if the queue has drained.
- A dock whose tabs have all gone closes, so later work does not find it open.
- A click on an Agent's activity icon opens that activity, whatever was left.

While the open tab's content is still loading, the dock shows as closed instead of
showing another tab. Its height is part of the bottom dock the timeline measures,
so a reader in history stays on their row when it opens, and a reader on the tail
stays above it.

### Questions

When expanded on `Questions`, the dock hosts the selected conversation's entire
awaiting-response queue, including legacy unstructured questions. Question
navigation (`< 1 / N >`) and `Submit` sit at the right end of the dock's bottom
bar. The card clips scrolled content to its
rounded top outline and rests on the composer's rule.
The question grows upward to its natural height, capped at 45% of the visible
viewport. The question timestamp renders beside the question heading inside the
expanded body.
The question area, footer controls, and disclosure icon update in the same
frame when the panel is toggled.
`useQuestionBatch` (`QuestionBatchBody` /
`QuestionBatchActions`) owns the single submission, its operation key and
retries.
Submit is available on the last question. Blank drafts become skipped results
when the batch is submitted. The submission names the open set it was built
from. If the set changes, the latest questions replace that agent's cached rows,
the panel reports the change, and drafts for still-open questions stay intact.
Drafts live in memory per agent and question and survive navigation, collapse,
and switching agents. Resolved and closed questions leave no drafts behind.
Successful submission refreshes the conversation's open questions. A failed
background refresh keeps cached questions silently without showing a failure
notice or opening the tab.

Pending forms appear here once. The right panel remains a document/Inspector
surface, and resolved questions arrive in the message list as ordinary system
notes rather than synthetic timeline cards. The former right-column card and
timeline form were rejected because they duplicated the answer surface and
separated it from the place the user composes a reply. A full stacked footer was rejected because expansion would shrink the message
viewport; the dock instead rises over the timeline, whose bottom slack keeps the
last message and the scroll-to-bottom control clear of it.

Open text questions have one answer box and no separate Note. Choice questions
keep numbered options and one optional Note. `note_suggestion` is a light
placeholder in the corresponding answer or Note box, not an initial draft.
Tab or Right Arrow applies it as ordinary foreground text. Enter in either field goes on: on a question that is
not the last it moves to the next question and puts the caret in its answer
field, and on the last one it activates Submit under the pending gate, on all
pointer types. Shift+Enter inserts a line break. IME confirmation
(`isComposing`, `Process`, or key code 229) stays with the input method; held Enter
does not submit repeatedly. A failed submission keeps drafts and its retry key. This same Tab/Right
acceptance applies to conversation reply suggestions.

While the dock is open it rises over the timeline's bottom edge; the
scroll-to-bottom arrow stays visible and clickable, floating `1rem` above the
dock's top edge with any tab expanded. No stylesheet
rule hides the arrow for an open dock.

In Host-backed Chat, the same dock is keyed by Agent UUID and its hosting Node.
The questions query sets `staleTime: 0` and reads cached open questions
immediately on revisit without gating on `isFetchedAfterMount`, so switching
away and back never hides open questions during the 5-minute cache window.
It reads the signed current question set and submits answers
through the selected Agent's current Host, including across authorized
ingress nodes. Submitting on the last question optimistically clears the
submitted question IDs from the open-questions cache so the panel dismisses
immediately without blocking on a spinner, while keeping drafts intact until the
server confirms `settled`. On `409 questions_changed` or a request failure, the
open questions are restored immediately with the change notice or error alert,
still-open drafts stay intact, and a failed retry reuses the same operation key.
The Agent's row loses its open-question mark at the same moment
(`app/live-conversation/optimistic-view.ts`): rows from before the Host applied
the answer do not bring it back, rows that include it are authoritative,
and a refused or failed answer restores it. Unread state is left to the read
rules.
A reply or skip appears as part of the Host's ordinary inbound chat after the
answer batch commits.
