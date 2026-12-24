# Autonomous learning loop (generation 1 of self-evolution)

An agent works with one eye on the future: it notices a reusable procedure, a durable fact, a flaw in its own prompt or
tools, and the system turns that into better skills, memory and issues. This is the first generation of the machine whose
second one rewrites code ([`self-code-evolution.md`](self-code-evolution.md)):

> **observe** -> **propose** -> **guardrail** -> **promote**

| Gen | Target | Guardrail |
|---|---|---|
| **1 (this file)** | skill and memory text, issues and pull requests | `git revert`, and a person who triages anything that becomes code |
| **2** | Meiva's own code | evaluation in a container, CI, pull request |

## Why it does not wait for the sandbox

Writing a skill, a memory note or an issue runs no new code. A bad text is reverted and a bad issue is closed. The
safety comes from reversibility and a person's gate on code, and both exist. [`non-goals.md`](../../docs/conventions/non-goals.md)
draws the same line.

## What ships

- **Notice, in the moment.** The system prompt section "Invest in the future" tells every agent to resolve a signal,
  escalate it, or file it as a task.
- **Mine what happened.** The `meiva-self-evolution` skill builds a dataset from real runs, finds the bad ones, ties them
  to changed skills and proposes fixes.
- **Keep memory in order.** The memory consolidation skill merges, corrects and prunes notes.

## What is left

1. **The pass that joins them.** Nothing runs these on a schedule by itself; a user has to assign them. A weekly
   Curator would take what the agents noted and what the mining found, remove duplicates against open issues and existing
   skills, and send each survivor to its place: a skill to a pull request, a fact to memory, a flaw to an issue. The
   parts exist (an agent script schedule, `gh`, the skills above), so this is a skill, not framework code.
2. **Pruning skills.** Memory has a steward and skills have none: move dead ones to an archive, rewrite stale ones,
   merge duplicates.
3. **Knowing which skills are used.** Nothing records that a turn loaded a skill. One event would let the Curator rank
   by use. It can start without it, from overlap and staleness.
4. **An objective grade** for "did this skill help". It needs replayable cases in a container
   ([`evaluation.md`](evaluation.md)). Until then the Curator's judgment and the person who triages are the grade.

## The promotion ladder

| What | Gate now | Later |
|---|---|---|
| Memory note | written directly | unchanged |
| Edit to an enabled skill | written directly; git reverts it | unchanged |
| New skill | a pull request that a person accepts | enabled directly after a track record |
| Issue | filed for a person to triage | unchanged |
| Pruning | archive, never delete | unchanged |

The issues that generation 1 files are the work queue of generation 2.

## Open questions

- **How strict the duplicate check on issues is.** Too loose floods the repository, too strict drops real ones. Start
  with high-confidence issues only.
- **Where in-the-moment notes wait** for the weekly pass, and how the pass marks them done.
- **When a new skill may be enabled without a person.** The trigger is a track record of accepted proposals, not a date.
