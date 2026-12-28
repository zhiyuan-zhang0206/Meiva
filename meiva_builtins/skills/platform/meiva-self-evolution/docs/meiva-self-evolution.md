# meiva-self-evolution skill — Multi-metric learning loop from real usage

## What it is

Meiva improves by observing its **real usage**. The built-in `self-evolution`
schedule (`schedules/jobs/self_evolution/`, registered in
`schedules/manifest.json`) polls fleet activity across hosts via
`POST /api/fleet/activity` and triggers a review batch whenever **any** enabled
threshold in `config.json` is crossed (OR semantics across user messages, turns,
spawned agents, estimated USD cost, optional output tokens, active work hours,
or elapsed wall-clock hours when there is real activity). **It is explicitly
not** a pre-merge gate, benchmark, or synthetic test suite: it reads things that
really happened.

The old weekly collection pipeline (`collect.py` / `mine.py` / `label.py` /
`record.py` / `record_shape.py`) has been retired in favor of the built-in
schedule and direct evidence review.

## Runtime layout

All runtime files live under `$MEIVA_HOME/self_evolution/` (per-deployment
private, never committed to the repo):

- `config.json` — `owner_agent`, optional `thresholds` (`min_user_messages`,
  `min_turns`, `min_spawned_agents`, `min_cost_usd`, `min_output_tokens`,
  `min_active_work_hours`, `max_elapsed_hours`; set any field to `null` to
  disable it, at least one required), and query limits. Absent config makes the
  schedule print a setup hint and exit `0`.
- `state.json` (mode `0600`) — per-host ISO cursors, `window_started_at`,
  `last_batch_id`, `rounds`, `messages_since_verification`, and
  `turns_since_verification`.
- `batches/<batch_id>/user-messages.jsonl` (mode `0600`) — filtered real `user`
  and `question_answer` rows for the round.
- `batches/<batch_id>/activity-summary.json` (mode `0600`) — `triggered_by`,
  `thresholds`, `totals`, `metrics_by_host`, `top_agents`,
  `failed_turn_samples`, `question_answers`, and `unavailable_hosts`. A failed
  turn is one that `failed` or was `interrupted`, except a turn the harness
  started by itself and a new input cut short.
- `batches/<batch_id>/manifest.json` (mode `0600`) — trigger reasons, file
  paths, per-host counts, `host_watermarks`, and post-round cursors.

## Loop summary

1. **Trigger:** multi-metric OR built-in schedule (every 6 hours; silent below
   all thresholds; cold-start safe on `max_elapsed_hours`; offline hosts never
   advance cursors; `owner_agent` excluded when configured by UUID).
2. **Analyze:** read `user-messages.jsonl` directly when triggered by user
   messages; when triggered by non-message metrics with few user messages, start
   from `failed_turn_samples` and `top_agents` in `activity-summary.json`. Confirm
   findings in source timelines, PRs, and artifacts. In every batch, check
   `question_answers` for repeated approval requests and
   [audit elapsed time against the task's time floor](../SKILL.md#2-analyze-see-the-mistake),
   including successful runs.
3. **Improve:** classify using `references/rl-bias-heuristics.md`; reversible
   Memory fixes can be proposed directly, while skills, prompts, hard guards,
   and permissions escalate with evidence.
4. **Verify:** quick check at `+300` messages, formal re-verification at
   `+1,000` messages; prune redundant rules once closed or escalate persistent
   recurrence into a tool/code hard guard.

## Question answer counts

`question_answers` reports `total_answers`, `direct_approvals`, and
`direct_approval_rate` under `overall` and under each observed title category
in `by_category`. Counts are per answered card in the exported batch. Skipped
cards are excluded. A direct approval selects only options marked as recommended
and has no nonblank comment. The rate is a fraction from 0 to 1 and is `null`
when there are zero answers.

Title keywords assign a card to the first matching category in this order:
`ui_screenshot_preview`, `delete_cleanup`, `rollout_release_restart`, `other`.

## Backpropagation analogy

When a skill edit warrants controlled replay, the evaluation loop optimizes
skill text like backpropagation optimizes weights: forward pass = agent runs a
task with current skills; loss = a person comparing the runs before and after
an edit; **backward pass (gradient) = directly ask the agent "what should
change"**; weight update = edit skill text. Replay remains optional, limited
to replay-safe read/compute cases, with the isolation limits documented in
`evaluation/SKILL.md`.

## Key dependencies

- [Skills index](../../../README.md) — full skills catalog
- [Skill System](../../../../../meiva/skills/README.md) — target library for skill improvements
- [skill-creator](../../skill-creator/README.md) — workflow for creating/modifying skills
- [Schedules](../../../../../schedules/README.md) — built-in `self-evolution` schedule contract
