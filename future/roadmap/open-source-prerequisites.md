# Open-source / scale-out prerequisites

Items that are **not** built because each Meiva deployment serves one user, and that become **required** when the
project is grown for adoption. They are not architectural noes: they do not go against the small core or the
fail-fast rules. They are listed so they are not mistaken for the permanent deliberate-no list.

The repository has been public since 2026-12-23. That was the first half of the gate. The second is a decision to grow the
project, and nothing here is scheduled until then.

## IM ingress channels (20+)

Today: Meiva has no IM support. Telegram and Feishu were retired on 2026-11-06 and
Weixin, the last adapter, with the whole IM bridge on 2026-11-08. The web UI, the
app and its notifications are the only surfaces.

For adoption: native ingress for the IM apps users actually live in —
Slack, Discord, WhatsApp, Signal, WeChat/Weixin, and the
long tail — is table stakes for adoption. Competitors (OpenClaw ~20, Hermes
22-23) treat channel count as a headline feature precisely because it is a direct
driver of "I can use this where I already am" → GitHub stars. Each channel is an
adapter on a Host; the shape is well-understood, the work is breadth not depth.

Why deferred, not rejected: a single-user fleet has exactly one user reachable
on one channel, so the count is pure cost now. A public project inverts that.

## Provider fallback chain

Today: single model *live per deployment*, fail-fast — if the provider is
down, the agent's view errors and a human swaps config. This is correct for
single-user (the operator is present to swap). "Single model" here describes
the default *operating* choice, not a capability ceiling — the registry
(`base/api_contracts/harness/model/model_catalog.py`) already backs several providers side by side, and any
agent can be spawned on any of them today via `config_overlay`.

For adoption: a public deployment cannot hard-fail when one upstream
provider has an outage or rate-limits. An ordered fallback chain
(DeepSeek -> Kimi / Qwen / Anthropic) becomes a real availability requirement.

Why this is *not* the banned "model fallback" non-goal at that point: the
non-goal (`docs/conventions/non-goals.md`,
`docs/decisions/engineering/design/simplification/2026-07-29-no-runtime-model-routing.md`) rejects fallback as a
way to *paper over model mistakes*, or an opaque cost/load router, for a
single operator who can just swap. For a public multi-tenant deployment,
fallback is an *availability* mechanism, not a mistake-shim — different problem,
different verdict. The non-goal stands for today's positioning; this bucket
records that it is scoped to today, not forever.

## Likely future neighbors in this bucket

Not committed, but the kind of thing that lands here when "grow the project"
becomes the goal: multi-tenant auth/isolation, per-user resource quotas, a
hosted onboarding path. Captured only so the bucket's intent is clear — it is
"things single-user-positioning lets us skip," and that set grows the moment
positioning changes.
