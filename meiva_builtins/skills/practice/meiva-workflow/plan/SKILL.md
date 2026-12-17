---
name: plan
description: "Turns agreed work into an executable task graph. Use when dependencies, parallelism, or checkpoints need planning before execution."
---

# Plan — Converge the Approach, Dependencies, and Checkpoints

Input: enough shared understanding to act, from a clear requirement or [Align](../align/SKILL.md).
Output: a converged, executable plan ready to align on or execute. For AI-dependent feasibility, approach, resource, or pace assumptions, use [capability-timescale](../capability-timescale/SKILL.md).

## When Plan Is Needed (and when it isn't)

**Plan is not mandatory ceremony.** A clear goal with a straightforward path executes directly. Use Plan when requested or when explicit mechanism design, ordered dependencies, uncertainty checkpoints, or multi-agent coordination materially improve the work. Scale down to a few ordered bullets for small serial tasks.

## Process

### 1. Check Intent & Ambition, Then Ground in Primary Reality

- **Check intent and ambition ([Align](../align/SKILL.md)).** Distinguish settled instructions from an open ambition bar. When an improvement or design request does not state whether the human wants minimal incremental adjustment or deeper structural simplification — and the two lead to very different plans — do not silently lock onto timid incrementalism. Investigate the primary mechanism far enough to ground the structural-simplification option (or contrast both options with a clear recommendation) so the human can choose their real ambition bar at Align.
- **Lock language and invariants.** Reuse established domain terms, preserve capabilities and agreements users rely on, avoid unrequested scope or transition scaffolding, and let explicit user authorization prevail over stale rules.
- **Read primary context, not only summaries.** Locate the actual artifacts, primary records, or executing code that govern the work (for repositories, check `AGENTS.md` and primary modules). Investigate what can change the plan's structure, not only surface telemetry summaries.

### 2. Close the Plan <-> Review Plan Loop (Agent-Internal)

For any non-trivial problem, treat your first plan idea as a revisable draft — never dump an unreviewed first draft onto the human. Before decomposing fine-grained steps and before Align, run an internal **Review Plan** pass using the relevant [Stage Heuristics](../SKILL.md#stage-heuristics):

- **Observations and cheap probes:** Do load-bearing numbers, sizes, rates, and behaviors come from primary records or a quick read-only probe rather than mental models or secondary prose?
- **Deconstruction and existing primitives:** Read [Deconstruct and Simplify](../../meiva-first-principles/deconstruct-and-simplify/SKILL.md) when redesigning a system, study, or process — can inherited categories, parallel tracks, or multi-step glue collapse into one simpler mechanism built on established primitives or standards?
- **Non-happy-path closure:** What state does the work land in under mid-flight interruption, cancellation, partial failure, rollback, or missing inputs?
- **Scope and tempo:** Step back and ask the meta-question — should scope or tempo widen, narrow, or slow down before execution?

**Bounded Fresh-Context Critic (substantial designs only, never simple or small serial tasks):** Before finalizing a substantial architectural, research-design, or operational-redesign plan, run one synchronous read-only fresh-context critic pass in the current turn using an in-turn subagent/reviewer tool when available (never in the background, and with zero external side effects; this internal critique is part of read-only planning). Give the critic only the problem statement, key measured facts, and draft plan — without your rationale — asking it to challenge inherited categories, reinvented primitives, unverified assumptions or metric blind spots, non-happy-path transitions, and scope/tempo framing. Adjudicate its points with quick read-only checks and fold valid simplifications into the converged plan.

Stop iterating once another Review Plan pass no longer changes the structure; keep discarded drafts internal and surface only decisive evidence or contrasts.

### 3. Decompose, Prioritize, and Set Checkpoints

Once the mechanism is sound, decompose into meaningful steps with clear outputs, verifiable completion evidence, and explicit serial vs. parallel dependencies:

- Prioritize steps that resolve consequential uncertainty; schedule a [tracer bullet](../references/working-principles.md#tracer-bullets) when an untested path controls the larger effort.
- Account for real bottlenecks: tool limits, verification capacity, human review attention, and external waits. Add duration estimates only when requested or required by a scheduling decision, grounded in Capability–Timescale evidence.
- Match capabilities ([Capability Matching](../SKILL.md#capability-matching)), naming selected skills/tools briefly in substantial plans (and rejected alternatives only when the trade-off matters).
- Connect important checkpoints to [Evaluate](../evaluate/SKILL.md) criteria (objective checks or anchored qualitative judgments from [Define Goal](../define-goal/SKILL.md)) and state what observation would revise the remaining plan.

Keep the plan format proportional: a short ordered list for small work; a compact overview, coupled metrics/criteria, task dependency table, critical path, checkpoints, and open risks/alternatives for substantial coordination.

### 4. Align Before Execute

When instructions and approach are already settled, proceed directly. When a plan introduces non-trivial design choices, reframes categories, or surfaces an open ambition trade-off, [Align](../align/SKILL.md) is the human-agent checkpoint separating Plan from Execute: present the converged mechanism, coupled observable measures, decisive primary evidence or contrasts, and real scope, ambition, or tempo choices (including whether to widen scope or slow down) so the human builds genuine cognitive understanding before execution begins.

## Don't

- Don't add a planning ceremony or critic subagent to straightforward tasks.
- Don't decompose into "open the file" micro-steps or hide unresolved decisions inside unverifiable steps.
- Don't hide uncertainty or unverified assumptions — label what was not tested.
