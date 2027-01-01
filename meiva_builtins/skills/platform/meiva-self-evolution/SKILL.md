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

Run these checks in every round.

- **Approval friction.** Read `question_answers` for card approvals and
  `inline_approvals` for short, bare approvals after visible confirmation prompts.
  Review counts and rates together. Use the inline sample pointers to check
  timelines for prior authorization and approvals required by policy.
- **Speed-of-Light audit.** Sample representative trajectories and recent PRs,
  including agents with high `active_work_seconds` or `turns` in `top_agents` and
  successful tasks or PRs with low active work but long elapsed time. Use the
  [Speed-of-Light method](references/rl-bias-heuristics.md#5-wall-clock--speed-of-light-insensitivity-bias)
  to derive the task's time floor and separate irreducible work, binding
  external constraints, and removable friction. Check alternative explanations
  before routing a concrete fix through Step 3.
- **Peer wake-ups.** When `activity-summary.json` includes `peer_activity`,
  compare no-op peer-only turns (recipient behavior) and routine mid-task reports
  (sender behavior) separately. A usable handoff may get no immediate action,
  and a sender may continue working after a valid handoff or escalation. Audit
  both against the original brief, inbox messages, and sender and recipient
  timelines. Preserve the method version, window, counts, and denominators.
  Keep assignments, probes, controls, mixed or in-turn inputs, uncertain cases,
  and missing links visible alongside the strict peer-only cohort. Report strong
  linkage and time-estimated linkage separately. Sample by harness and role,
  including unacted-on handoffs, silent tasks, and delayed production risks.
  With insufficient coverage, record the gap and defer a trend conclusion.
- **User-visible messages.** Judge a shown or hidden message by the core
  user-attention test, against what the user expected at that moment. A status
  question alone is the user looking when they want to, not a missed report.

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

#### Peer reporting guardrails

Use a fixed, versioned pre-change baseline and take shadow measurements first.
At both `+300` and `+1,000` new user messages, record eligible new peer tasks,
strong-link coverage, and mature denominators alongside the sender and receiver
noise measures. Match tasks by explicit task ID first, then by a unique PR and
sender–recipient pair when needed. Record ambiguous matches as unattributed.
Count each task once per guardrail.

- **Rework rate (proxy).** Among delivered tasks observed for at least 48 hours
  after delivery, count those that returned to substantive editing or testing
  after a reviewer or user identified a missed original goal, boundary,
  verification, or deliverable. Track new requirements, scope added during
  independent review, and flaky CI reruns separately. Record the original
  acceptance item, the correction and follow-up work, and observation coverage.
- **Silent drift rate (proxy).** Among attributable tasks that reached a
  terminal state or passed an explicit budget or deadline, count those where
  the worker had evidence of a blocker, scope deviation, or material risk and
  missed a chance to request necessary intervention before a delegator inquiry,
  timeout, refund, shutdown, or reassignment. Sample those events and task
  reopenings against the original task. Check when a decision became necessary,
  whether it was requested and remained unanswered, and the recipient's
  availability. A long tool gap, declared wait, or quiet background run alone
  is insufficient evidence. Report right-censored tasks separately. Track the
  count and age of completed results still undelivered and the tail of the
  delay from completion to delivery.

Expand the guidance to standing and one-off tasks once noise declines and both
guardrails are stable on mature cohorts. If the failure recurs across two
checks, escalate to the platform owner under Step 3 with the original traces.
Keep both scenarios when evaluating edits to the
[peer reporting contract](../../../features/fleet/skills/meiva-fleet/SKILL.md#peer-reporting-contract).

- **Keep in the work record.** An intermediate check passed, remaining
  validation is in flight, and the delegator has no action to take.
- **Send immediately.** Work exceeded the authorized scope and auto-merge is
  enabled. Tell the action owner what changed and ask them to prevent the merge.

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
