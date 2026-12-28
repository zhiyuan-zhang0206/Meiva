# Memory inheritance

An ancestor shares standing content with its descendants by writing it as pure
Markdown into `<workspace>/memory/INHERIT.md` — no fences or special tags. Every
descendant within `memory_inherit_depth` hops up its effective parent chain
(nearest first) receives the body of each ancestor's `INHERIT.md` as part of its
[standing context](../../../../meiva_meta_harness/docs/agents/harness/recall.md): at the start of a
session and after a compaction, on every harness. Only `INHERIT.md` is
injected; optional detail files under `memory/inherit/<slug>.md` stay on disk for
descendants to read on demand.

The parent above an Agent is the Agent the user nested it under when there is one
(`nested_under` in its registry row), else the Agent that created it (`parent`). A
nesting change takes effect at once: the next context window reads the new parent's
chain, and taking the nesting off puts the birth parent back in force. The birth
record stays as history.

## Across Hosts

The chain is read from the Hosts that hold the ancestors; nothing is copied and
nothing is polled. A Host answers for the consecutive layers it holds: the asked
Agent's own Host first, and for a parent above them on another Host, that Host's
peer route (`/host-local/ancestor-memory-peer`) with the same query. That Host
answers with every consecutive layer it holds and the parent above them when that
parent is on another Host, so the walk crosses once per Host it needs and reads
all of one Host's layers in one reply. One window's read stops at
`ANCESTOR_CHAIN_DEADLINE_S` (3 seconds).

An ancestor that no Host holds any more — every Host answered that it does not
have it — ends the walk there and is not missing; only a Host that gave no answer
is named missing and asked again. When an ancestor's Host does not answer, the
window opens anyway. Its note first names the ancestor that did not answer (its
UUID, and its Host when the walk knew which Host to ask) and says the Host asks
again at the start of every turn. At each turn start the Host asks again in the
background — the turn that is starting is never held up by a Host that does not
answer — and, when memory arrives that the window did not get, adds one system
notice with the layers that arrived since the window — never a second notice for
the same layer. A notice that could not be stored is owed at the next turn start. When
the Agent's own Host gives no answer, no ancestor is known yet: the window names none, and
the Host asks again in the same way. A new window ends the asking for the window before it,
also of a read that is still under way. A change of parent or taking the nesting off drops the record of
what was missing for the old parent, so the old parent's memory is never delivered
later under a new one, and a walk that was already waiting when the nesting was
written leaves that record alone. This record is kept in Host memory, keyed by
Agent, and not stored; a Host restart forgets it, while the open window keeps its
note naming what it missed and a new window asks again.

## Quiet notices

Every notice the Host stores for inherited memory — the turn-start delivery and
the nesting notice — is quiet: its inbox row carries `payload_json`
`{"opens_turn":false}`, and its timeline item is completed from the start, since
it waits for no turn. It appears in the timeline at once, and it opens no turn
of its own. An idle Agent shows it and reads it with the next turn that other
input opens, in the same batch as that input; a running turn takes it at its
next tool-call boundary. Because the mark is stored with the row, a Host restart
wakes the lane but opens no turn for it either. The mark adds no inbox kind or
other stored enum value; a Host version that predates it ignores the key and
reads the notice as ordinary input, so it may open one turn but the Agent still
starts.

A quiet notice is not waiting input: it does not hold up compaction or a harness
switch (the switch wakes the Agent when no other input opens a turn), it does not
keep an idle session open, and an idle Bridge session is offered it only together
with input that opens a turn — never alone. A running Bridge session receives it
as a steer input like any other.

## The nesting notice

When the user nests an Agent under another (`POST /api/agents/<agent>/nest`,
`meiva agents nest`), the Agent's Host reads the inherited memory the nesting puts
in force first (up to the same 3-second deadline), then writes the nesting, then
stores one quiet system notice for the Agent; an active Agent's nesting whose
notice cannot be stored is taken back, while the write and its notice reach their
end together even when the request is cancelled. A nesting of an Agent that is not
active on its Host is kept without a notice. The notice names the new parent
(`#alias uuid (label) on Host node` or the UUID when the parent's Host did not
answer) and carries the inherited memory that applies, or names the ancestor whose
memory could not be read, or says the ancestors share no memory right now. Taking
the nesting off names the birth parent or says the Agent has no parent now and
that the inherited memory from the previous parent no longer applies; when the
nesting reads nothing (no parent, or `memory_inherit_depth` 0) the notice is only
that opening sentence. An Agent without a profile, such as an attached Bridge
session, reads the default settings and shows its paths as they are. The notice
is quiet: it appears at once in the timeline, is inserted into a running turn when
the Agent is working, and opens no turn when the Agent is idle (its next turn
reads it).

## The entry body

`extract_inherit_body` strips CRLF, an optional leading YAML frontmatter block
(skipped via the same split the pool validator uses) and surrounding whitespace;
what remains is the ancestor's section. A missing, unreadable or empty file
contributes nothing.

## Size guardrails

One oversized body must not balloon every descendant's context: the per-block
cap (`memory_inherit_max_block_chars`) applies first, then the total budget
(`memory_inherit_max_total_chars`) clips the crossing section to its remainder
and omits the rest behind one marker; `0` disables either. The window note and the
turn-start notice use the same rules. Truncation leaves visible markers that name
the source as `host:path`: `[truncated at N chars — full entry: host:path]` for a
clipped block and `[truncated: the N-char inherited-memory budget is reached —
omitted or cut short: host:path, ...]` for the total budget; a warning is logged
with the lengths in the shared character measure.

## The rendered text

One section per ancestor, nearest first, behind the framing, with no timestamps, so unchanged
content renders the same bytes. Each section header names its source file:
`## ancestor #alias uuid (label) — host:path`. Nothing is rendered when
`memory_inherit_depth` is 0 or no ancestor declared anything.

`meiva_meta_harness/agent_host/invocation/composer/inherited_blocks.py` decides from plain values
how the body of one entry is clipped and the text rendered with both caps applied.
`composer/memory_notes.py` beside it renders the inherited note from layers and adds the note
that names unreadable ancestors. `host_runtime/serve/inherited_memory.py` records what a context
window received, asks again in the background at a turn start and gives the nesting notice;
`domain/inbox/quiet_notice.py` reads the quiet mark of a notice; `fleet/ancestors.py` is the
walker that reads the chain across Hosts.

See also [meiva_memory](meiva_memory.md) and
[Text length budgets](../../../../meiva/support/packages/docs/text-budget.md).
