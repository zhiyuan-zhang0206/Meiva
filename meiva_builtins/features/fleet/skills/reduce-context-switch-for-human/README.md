# reduce-context-switch-for-human — Interrupt Discipline

## What it is

Every visible message costs attention, including queued unread messages. The
[skill](SKILL.md) applies the core user-attention test before choosing recipient
and queue versus push. Useful requested results, important changes and needed
corrections remain visible; routine work stays in records or owner reports.

## Discipline

Ask collects user decisions; publish or the configured text protocol delivers
results that pass the core attention test. Completion alone does not require a
user message. Unread publications and unanswered questions
remain durable. New entries never overwrite them. The bundled skill owns
delegation routing and follows the
[Fleet peer reporting contract](../meiva-fleet/SKILL.md#peer-reporting-contract)
for cadence. Explicit answers settle questions; reading or ignoring an entry
never grants authorization.

## Push Posture: Only Push for Truly Urgent Matters

Out-of-band pushes are only allowed for truly urgent matters: irreversible risk en route / entirely blocked on user / user explicitly asked to be woken. Other qualifying results stay in the queue; routine internal results stay in records. Since 2026-09-20 the core rules are a **platform default**: the system prompt carries them to every agent under `When to surface to the user`. The agent applies that guidance when choosing when to interrupt. push = deliver to where the human actually is, channel chosen by agent — the skill determines *when*, not *how*.

## Key Dependencies

- [Ask](../../docs/ask.md) — the question channel itself (`meiva.ui.ask`)
- [meiva-fleet skill](../meiva-fleet/README.md) — fleet general outline of the same communication dichotomy
- [Skills index](../../../../skills/README.md) — available communication skills
