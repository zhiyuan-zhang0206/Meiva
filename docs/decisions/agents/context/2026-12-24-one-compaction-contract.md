# One summary contract for every way to compact

This records choices made while compaction was built, before the plan that held them was removed.

## Context

A Meiva Harness context is compacted in three ways: the framework forces it above the hard ceiling, a `/compact`
command or the soft reminder asks for it, or the agent calls `meiva.self.compact(summary)` by itself. Each once had
its own copy of the summary instructions. A loose "please summarize" let a long history collapse into a few lines.

## Decision

- **The contract lives in the `meiva.self.compact` docstring.** It names the mandatory sections and how to write
  them. The three triggers are short openers that refer to it. The forced request appends the docstring, because the
  model cannot call `meiva.help` while it writes that summary.
- **Compaction replaces the whole history.** Nothing raw is carried over. The reader of a summary is the same agent
  with a cleared context, so it is written in the first person under a fixed header.
- **The header says that a compaction just happened, and the summary leaves out the command that asked for it.** The
  replacement removes every other record of the compaction. An agent that finds a `/compact` quoted in its summary runs
  it again, on every turn.
- **The template is the quality defense.** The one check on a forced summary is its length: a short one is asked for
  again, and when every attempt stays short the turn fails with the history intact.
- **The agent is not told how much context it has left.** The reminder says that it is time to wind down, with no
  number.

## Alternatives rejected

- **A validator that accepts or rejects a summary** (length, opening words, sections present). It manages an ambiguity
  that the instruction should remove. A model that ignores mandatory sections is a regression to see, not to hide.
- **Keep a raw tail of recent messages.** The cut must not split a tool call from its result, and the summary already
  quotes the last turns.
- **Let the model decide when to compact from its remaining budget.** Published experience with a budget-aware model
  was that it rushed and left work unfinished with ample context left, and misjudged how much it had.
- **A ladder for a compaction request that itself overflows.** The cap on each tool result and the distance between the
  ceiling and the window already prevent it.

## Consequences

One edit to the docstring changes every way to compact. The thresholds are a separate decision:
[they live in the model registry](../../llm/2026-12-23-compact-thresholds-live-in-the-model-registry.md).
Current behaviour is in the
[context window documentation](../../../../meiva_harness/agent/graph/docs/context-window/context-window.md).
