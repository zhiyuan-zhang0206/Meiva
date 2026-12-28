---
name: meiva-self-evolution
description: "Runs the multi-metric real-usage learning loop from fleet activity and user-message batches. Use when processing a self-evolution batch, diagnosing recurring corrections, failures or high-cost loops, proposing evidence-based fixes, or verifying prior fixes."
---

# Self-Evolution

Meiva improves by observing real fleet usage collected by the built-in
`self-evolution` schedule (see `schedules/README.md`). Triggering follows
**accumulated activity volume (OR across enabled metrics), not a fixed calendar**:
a round fires as soon as any enabled threshold in `config.json` is crossed
(user messages, turns, spawned agents, estimated USD cost, optional output
tokens, active work hours, or a wall-clock fallback when there is real activity).

This is NOT a pre-merge gate, a benchmark, or a synthetic test suite. It reads
what actually happened.

## The four-stage loop

### 1. Trigger (multi-metric OR built-in schedule)

The built-in `self-evolution` schedule (disabled by default; enable on one
coordinator host via `meiva schedules start`) runs every six hours, polls
`POST /api/fleet/activity` with per-host cursors, excludes `owner_agent` (when
configured by UUID) so its own turns never trigger the next round, and stays
silent while no threshold is met. On threshold it writes three `0600` files:

- `$MEIVA_HOME/self_evolution/batches/<batch_id>/user-messages.jsonl` — filtered
  real `user` and `question_answer` rows
- `$MEIVA_HOME/self_evolution/batches/<batch_id>/activity-summary.json` —
  `triggered_by` reasons, `thresholds`, `totals`, `metrics_by_host`,
  `top_agents`, `failed_turn_samples`, `question_answers`, and `unavailable_hosts`
- `$MEIVA_HOME/self_evolution/batches/<batch_id>/manifest.json` — batch
  metadata, paths, `triggered_by`, `host_watermarks`, and post-round cursors

and wakes `owner_agent` with the triggered reasons and both primary file paths.
Offline hosts never advance their cursors, so no activity is skipped when they
return.

### 2. Analyze (see the mistake)

Pick your entry point based on `triggered_by` in `activity-summary.json`:

- **Triggered by `user_messages`:** read all raw rows in `user-messages.jsonl`
  directly (**do not rely on keyword filters** that can drop real corrections
  or terse follow-ups), then cross-check `activity-summary.json`.
- **Triggered by non-message metrics (`turns`, `spawned_agents`, `cost_usd`,
  `output_tokens`, `active_work_hours`, or `elapsed_hours`) with sparse or zero
  user messages:** start from `failed_turn_samples` and `top_agents` in
  `activity-summary.json` to find possible retry loops, tool breakage, or
  wasted spawning.

Use `activity-summary.json` as a signal and sampling index. For message,
failure, and speed findings, read the original agent timelines, associated PRs
(diffs, review exchanges, CI timings), and run artifacts where available.
Establish the semantic task and what verified completion required before
combining signals to diagnose root cause.

Every round, check both:

- **Approval friction.** Read `question_answers` for the overall and per-category
  recommended-without-comment rate and answer counts. Use high rates to find
  repeated approval requests and confirm prior authorization in the timelines.
- **Speed-of-Light audit.** Sample representative trajectories and recent PRs,
  including agents with high `active_work_seconds` or `turns` in `top_agents` and
  successful tasks or PRs with low active work but long elapsed time. Use the
  [Speed-of-Light method](references/rl-bias-heuristics.md#5-wall-clock--speed-of-light-insensitivity-bias)
  to derive the task's time floor and separate irreducible work, binding
  external constraints, and removable friction. Check alternative explanations
  before routing a concrete fix through Step 3.

### 3. Improve (fix the system)

Before writing a fix, read [RL bias heuristics](references/rl-bias-heuristics.md)
and classify the mitigation top-down:

- **Shared Memory conflicts or gaps** (reversible): propose or update Memory
  directly with verification evidence.
- **New or changed skills, system prompts, tool/code hard guards, or permission
  boundaries**: bring trace evidence and the proposed diff to the platform
  owner or user for approval before landing.

Record why earlier mitigation levels are insufficient and keep case-specific
primitives out of Core.

### 4. Verify (check the effect)

Track every landed fix in the case ledger by cumulative new activity:

- **`+300` messages (quick check):** confirm the symptom did not immediately
  recur and no new friction replaced it.
- **`+1,000` messages (formal re-verification):** if recurrence stays zero,
  close the case and prune any redundant rules or notes; if the mistake keeps
  recurring, escalate it from prose guidance into a tool or code hard guard.

## Method context and optional replay

- Read [method context](references/method-context.md) when the reflection and
  trace-mining analogy needs explanation.
- When a proposed skill edit warrants controlled replay, read
  [evaluation loop](references/evaluation-loop.md) and the
  [evaluation sub-skill](evaluation/SKILL.md). Only replay-safe read/compute
  cases are eligible, and replay is optional — never the default.

## Principles

- **Read raw evidence, never skip by keyword.** Short replies often carry the
  sharpest corrections; sparse-message batches still carry failures and cost
  signals in `activity-summary.json`.
- **Read what happened; do not re-run by default.** Trace evidence is cheaper
  and truer than synthetic reproduction.
- **Attribution is a hypothesis.** Confirm root cause in the real timeline
  before blaming a skill or prompt.
- **Bias to a concrete fix.** A finding without a specific edit or routed
  escalation is incomplete.
- **Escalate repeat failures to hard guards.** If prose fails verification
  twice, move enforcement into code or tools.
