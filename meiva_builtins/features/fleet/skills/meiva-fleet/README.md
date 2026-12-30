# meiva-fleet skill — Fleet Collaboration Master Outline

## What It Is

The master outline of the fleet collaboration methodology (`meiva_builtins/features/fleet/skills/meiva-fleet/SKILL.md`, loaded name `meiva.skills.meiva_fleet`, indexed in every agent's prompt like every other loaded skill). fleet = a graph of agents working toward a human goal; the human only controls **decomposition** (how the work is split) and **judgment** (the results that come back), never opening any agent's conversation. Agents are general-purpose—their division of labor comes from the spawn-time instructions, not from which skills they were handed: a worker's index already lists everything its machine has.

## Parallel Work

Proactively parallelize independent work. Do not let a separate piece of work
queue behind your current one: spawn a fresh agent with a written brief, or
message an existing idle peer that already holds the context. Keep short or dependent work local, respect
existing ownership, and continue other actionable work while delegates run. The orchestrator reference describes
context selection and assignment boundaries.

## Communication Bisection

Applying "any agent reaches the user directly, no relay chain" to every message lets raw worker output flood the user queue. The bisection prevents this:

- **Authorization / decisions** (things only the user can determine)—reach the **user directly** from any depth (user sovereignty preserved).
- **Delegated reports** that meet the
  [peer reporting contract](SKILL.md#peer-reporting-contract) go to the
  **delegator** via `send_message` for aggregation.
- Without a delegator, apply the core user-attention test before direct delivery.

## Autonomous Batch Work (Autonomy Dial Implementation)

The Autonomy axis of the Two Dials (who consumes evidence to make decisions) conventions during batch autonomous work:

- **One approval buys high Autonomy**: before batch autonomy, package the scope, intended work and budget cap into a **single** `meiva.ui.ask(...)`; the user's reply authorizes it, and **the original text is recorded** into the agreed handoff record. After approval, do not ask step-by-step; whether the user is online does not change behavior.
- **Safety boundary** (the authorization broadens what can be done, does not remove guardrails): only produce PRs without merging, do not send outward messages, do not touch prod, do not spend money beyond the authorization.
- **Usage reminders**: the independent `meiva-dynamic-workflow` usage script selects agents, a window, and birth lineage. It notifies responsible peers; agents choose graceful convergence, preservation, or handoff.

## Reference Sub-documents

- `reference/orchestrator.md` / `reference/worker.md` — per-role deep-dive manuals: delegator semantics of the first prompt, delivery path (results = write a file + send the path, siblings only consume published artifacts), reporting discipline.
- The goal-mode watcher (wake and judge when the goal is idle) is `scripts/watch_idle.py` of the meiva-goal skill; Fleet keeps no copy.
- `meiva-dynamic-workflow` owns the independent usage report and optional notification script; Fleet provides task coordination only.

## Key Dependencies

- [interruption discipline skill](../reduce-context-switch-for-human/README.md) — the same bisection on the notification queue side
- [Ask](../../docs/ask.md) / [Spawn](../../docs/spawn.md) / [Agent Directory](../../docs/neighbors/agent_directory.md) — the SDK primitives orchestrated by the skill
