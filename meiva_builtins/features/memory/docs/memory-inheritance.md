# Memory inheritance

An ancestor shares standing content with its descendants by writing it as pure
Markdown into `<workspace>/memory/INHERIT.md` — no fences or special tags. Every
descendant within `memory_inherit_depth` hops up the ancestor chain (nearest
first) receives the body of each ancestor's `INHERIT.md` as part of its
[standing context](../../../../meiva_meta_harness/docs/agents/harness/recall.md): at the start of a
session and after a compaction, on every harness. Only `INHERIT.md` is
injected; optional detail files under `memory/inherit/<slug>.md` stay on disk for
descendants to read on demand.

The Host reads the chain from each Agent's effective parent: the Agent the user nested it
under, when one is set, else its record of birth parent. Entry files are read from this
machine's workspaces: an ancestor on another machine is skipped and named in the footer.

## The entry body

`extract_inherit_body` strips CRLF, an optional leading YAML frontmatter block
(skipped via the same split the pool validator uses) and surrounding whitespace;
what remains is the ancestor's section. A missing, unreadable or empty file
contributes nothing.

## Size guardrails

One oversized body must not balloon every descendant's context: the per-block
cap (`memory_inherit_max_block_chars`) applies first, then the total budget
(`memory_inherit_max_total_chars`) clips the crossing section to its remainder
and omits the rest behind one marker; `0` disables either. Truncation leaves
visible markers and a warning; the lengths are the shared character measure.

## The note

One section per ancestor, nearest first, behind the framing, with no timestamps, so unchanged
content renders the same bytes. There is no note when `memory_inherit_depth` is 0 or no ancestor
declared anything.

`meiva_meta_harness/agent_host/invocation/composer/inherited_blocks.py` decides from plain values which
ancestors this machine can read, the body of one entry, and the text with both caps applied.
`memory_notes.py` beside it reads the files and logs the warnings.

See also [meiva_memory](meiva_memory.md) and
[Text length budgets](../../../../meiva/support/packages/docs/text-budget.md).
