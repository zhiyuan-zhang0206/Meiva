# The Meta-Harness owns standing context and Recall

## Context

An external harness (Claude Code, Codex, Antigravity) got its standing context from a one-shot
`meiva-harness --prompt` process: the working rules, the memory indexes, inherited memory and Skill
Recall. The Host then added its own notes to the result. Consequences:

- A machine without Meiva Harness used a second, shorter composer in the Host: identity, timezone,
  turn guidance and project skills, with no memory, no working rules and no Recall.
- Each input that could trigger Skill Recall started a process and loaded the chat model catalog.
- The skills already offered were kept in memory and never cleared, so after a compaction the
  Agent had lost an offer and could not get it again.
- Memory Recall ran only as a Meiva Harness graph hook that no production graph registered. It ran
  for no harness at all.

## Decision

The Meiva Meta-Harness (MMH) composes both, in `agent_host/invocation/composer/`:

- **Standing context** is everything an Agent is told before its first input. It is sent again after
  every compaction, in full.
- **Recall** adds notes to one input. Skill Recall names skills that fit it, Memory Recall quotes
  shared-memory passages that fit it.

Guidance about one harness's own tools stays with that harness. Meiva Harness keeps its pre-action
checks, long-running work, workspace and UI delivery sections.

**What a window has been offered is held in Host memory, keyed by Agent.** Closing an idle session
does not lose it. The record is cleared when the harness accepts standing context, because that opens
a new window, and an offer is recorded only when the harness accepts the input that carried it. A
rejected input therefore offers the same skills again.

**Recall never blocks an input.** A missing key, an unreachable provider or an expired deadline means
no note.

**`passive_memory_recall_enabled` is off by default.** It was on, but nothing ran it, so its effect in
production is unknown. It stays off until real sessions show what it adds beyond the memory
index every window already carries.

**Every recall query goes to the reranker; there is no vector-similarity floor before it.** The floor
was a minimum on the best candidate's cosine. In a replay of real inputs the best cosine stayed in a
narrow band and did not follow relevance: an input whose best note the reranker scored low could have
a higher cosine than one with several useful notes. The floor stopped nothing, and no higher value
would have separated the two.

## Alternatives rejected

- **Keep `--prompt` and require Meiva Harness everywhere.** Memory would still depend on one harness
  being installed for the other three to work.
- **Store the offered skills in `agent.db`.** The only loss it prevents is one repeated offer after a
  Host restart, about 35 tokens per skill. That does not pay for a table and its upgrade.
- **Read the offers back from the harness's own transcript.** Each harness has its own format, and the
  record can lag behind the input being prepared.
- **Let Recall ask the reranker for skills too.** Skills and notes have different questions and
  thresholds; sharing one request would couple two switches.

## Consequences

- One text for each rule, for every external harness. Until Meiva Harness takes its standing context
  through the same channel, it still renders its own copy of these sections, so no release is cut
  between the two changes.
- A Host restart can repeat one offer per skill or note.
- The conversation Recall judges comes from the MMH timeline, so it is the same for every harness.

Followed by: [Meiva Harness gets its standing context from the Meta-Harness](2026-12-23-meiva-harness-gets-its-context-from-mmh.md).

Partly superseded by: [Workspace files and working rules belong to every harness](2026-12-24-workspace-files-belong-to-every-harness.md).
