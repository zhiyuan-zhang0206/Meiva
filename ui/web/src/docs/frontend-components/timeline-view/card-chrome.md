# Timeline card chrome

`components/timeline/row.tsx` — `TimelineRow` — renders three visual tiers:
1. **Human message** (a user message, or the user's [answers to questions](question-answers.md); `isFromUser`): a right-aligned conversational bubble (`data-testid="user-message-bubble"`, `max-w-[85%] sm:max-w-[min(70%,34rem)]`, display-ready body without frontend header parsing) wrapped in a bubble-width hover/touch scope (`data-testid="user-message-hover-scope"`, `w-fit group/msgcard pointer-events-none pb-4 -mb-4`, with `pointer-events-auto` on the bubble) and a right-aligned hover chrome band (`CARD_FOOTER_CLS`, `h-4 pt-1 whitespace-nowrap`) below it so hovering empty space beside or beneath the bubble never reveals the band, while moving straight down from the bubble onto Copy keeps it open.
2. **Agent reply** (`agent_chat` with `user_facing !== false`): unboxed Markdown prose directly on the canvas (`data-testid="agent-message-prose"`) and a right-aligned hover chrome band (`CARD_FOOTER_CLS`) below it (primary timestamps and Copy align uniformly on the right).
3. **Secondary work item** (thinking, tool call, tool output, system prompt, attach, inter-agent / categorized system inbound such as `Shell`, `Watcher`, `Schedule`, `System`, all non-silent `system_marker` cards including notes, memory, lifecycle, `Background task`, `System notice`, `Error`, and non-user-facing `agent_chat` with `user_facing === false`): a borderless `MessageCard` + `CardHeader` (icon, title or summary, and inline chevron) inside an inline `TurnBlock` (`ml-1.5 pl-2` indentation), with its expanded body flush with the card header (`px-1 pt-0.5 pb-1.5`, or `pb-4` when mounting a message footer, no nested body indentation) and `code_output` / non-human items rendering their full payload without splitting a separate first-line header. Inside an opened `TurnBlock`, only `agent_chat` opens by default; every other secondary card starts collapsed. Non-message secondary items omit below-card chrome, while expanded copyable secondary messages (inter-agent / external-agent messages and non-user-facing `agent_chat`) mount the same borderless right-aligned `CARD_FOOTER_CLS` hover chrome band (timestamp + compact Copy, outside `[data-quote-body]`) as primary messages.

## Tool output headers

A tool output's header names the tool of the call it answers after its own
status: `Running for 3s · Bash`, `Ran in 1.2s · search_web`, `Output · Read`.
Parallel calls are listed together before their outputs, so a row's position
does not say which call it belongs to. The name reads as it does in the call's
header: the call's `source`, which is the tool of an external harness. An
`execute_code` block has no `source` and reads as its recorded SDK calls
(`agents.spawn × 1 · files.read × 3`), or as `execute_code` when it has none, as
while it runs.
`TimelineGroupList` finds the call by the output's `parent_item_id` among all
loaded items. An output without a parent, or whose call is on an older page that
is not loaded, shows its status alone. The icon is `Terminal` for every output:
it tells an output from a call, whose icon follows its tool, and does not change
when the older page brings the call.

## Uploads, message times and Copy

Delivered upload rows (`system:upload`) display the original message body.
Structured files appear above it as image thumbnails or file links. A
thumbnail opens the image viewer. Images whose preview fails show a file link.

Current Chat uses the Host's recorded input time and reply publication time
in these same footers. A missing time leaves the corresponding message
unstamped. Current reply drafts and Host Work steps have no message timestamp.

Copy is **decided per block kind**, in `messageCardConfig`'s `copy` field — a
whitelist, not "everything except …", so a kind added later has to opt in rather
than inherit a button. Only the kinds whose payload is a message a reader can
quote offer it: `inbound_chat` from a human or an agent (a peer or an external
agent, with Copy preserving the display-ready payload via `copyPayloadFor`)
and the agent's own reply (`agent_chat`). The user's answers to questions are such a
message too, and Copy takes their stored text with all options. A system-generated inbound —
scheduler, watcher, framework — is not text a person or an agent wrote and
carries none. Thinking, tool calls and their output, the system prompt,
attachments and system notes are the agent's machinery, not its conversation, and
mount no copy control anywhere in the block: the band's button and the
body-level one are the same decision (`PythonCode` gets `copy={false}`, the
code-output envelope has none), and a body-level button is no longer a way to
"keep" Copy on a kind the whitelist excludes. A still-streaming primary reply
keeps its stamp (`justify-end`) but never Copy. A kind that offers neither Copy
nor a stamp mounts no band at all, so there is never an empty strip under a block.

A delivered reply carries no read marker of its own: unread state is not drawn on the timeline. What the reader has seen is one position per agent, advanced when the conversation is open in a visible page; the timeline reveals the first delivery past it on entry (see [the agent sidebar](../agent-sidebar.md)).

For primary messages, the band **sits symmetrically in the 20px gap below the
block, outside the message box**, so the time reads as a clean separator between
blocks instead of eating the message's own bottom padding. `.timeline-item` owns
that reservation: it pads its bottom by `1rem` (16px) and hands the height back
as a `-1rem` negative margin (`[data-virtual-group]` adds `py-1` around each
group on top of `space-y-3`, yielding uniform 20px block-to-block spacing and
symmetric ~5.5px visual clearance above and below the 12px chrome band). Drawing
the band inside `.timeline-item`'s own padding keeps it unclipped by
`content-visibility: auto` paint containment; inside `[data-turn-id]`, child
`.timeline-item` rows reset `padding-bottom: 0; margin-bottom: 0` because they
carry no below-card timestamp band. The stamp's rect must stay inside every
clipping ancestor.

The stamp renders as a `<time>` with the message wording (`Just now`, `3 minutes
ago`, `16:56`, `Yesterday 16:56`, or a weekday and date) and no brackets; its
exact absolute time is the `title` tooltip and the accessible label
(`3 minutes ago (2026-05-06 Wed 16:56:29)`), so the visible text can trade
precision for readability while assistive technology still receives the exact
time. It uses the 24-hour clock (`useTimeFormat` has no viewer 12/24-hour
setting), re-renders only when its visible label changes, and renders the exact
absolute time on the server until hydration. It renders at `text-[9px]`; Copy
is a `size-2.5` icon with no padding, so the control
fits the 12px band instead of overlapping the message edge it sits below, and
reads no taller than the stamp beside it (at `size-3` the glyph is visibly
bigger than the time). Its hit area is an invisible `after:-inset-1`
box, not a painted one.

## Reveal rules

| State | Band |
| --- | --- |
| Pointer over the block (`group-hover/msgcard`) | visible, interactive |
| Focus anywhere inside the block (`group-focus-within/msgcard`) | visible, interactive |
| Neither | `opacity-0` and `pointer-events-none` — not painted, not clickable, and still reachable by keyboard (focusing Copy reveals it) |
| Touched on a coarse pointer (`TimelineRow` holds the band up for 6 s) | visible, interactive; hidden again after the window |

`opacity: 0` alone still hit-tests, so the hidden state gates `pointer-events`
too. The hidden chrome deliberately stays in the accessibility tree: a screen
reader does not hover, and removing it would take Copy away from every non-pointer
user. A touch device has no hover, so touching a block is its reveal gesture: the
band comes up for `TOUCH_REVEAL_MS` and drops again, instead of standing painted
under every message for good. A mouse press does not take that path.

Parent: [Timeline View](timeline-view.md).
