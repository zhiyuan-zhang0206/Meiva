# Spawn Boundary: Fork Config and Creation Acceptance

`POST /api/keyed/v1/agents` takes an explicit per-agent config overlay. The row
stores it as sent, and the agent applies it at boot
(`apply_config_overlay`, only `per_agent=True` fields), so an unknown field —
including a leftover `config["preset"]` — fails that boot. Spawn requests
reject unknown top-level fields with 422.

`harness` names the runtime loop the agent is born on (`meiva` by default, or
`claude_code` / `codex` / `antigravity`). It is written once in the birth
transaction and a `BEFORE UPDATE OF harness` trigger rejects any later change, so
restart and repair cannot move an agent onto another runtime. An
unknown value fails schema validation with 422; nothing falls back to the default.
A fork inherits its source's harness, and naming a different one returns 400
`fork_harness_mismatch` with the source's value in the detail — the rule is
enforced inside the birth transaction, not only here. A harness no launcher can
start yet is refused at the same boundary with 400
`harness_not_launchable`: the receipt names no agent, because the transaction
rolls back before the row exists. See
[agent harness identity](../../../../base/agents/docs/harness/harness.md).

A fork must keep the source's effective config so its inherited context stays
cache-valid: only ADDITIONS to `skills_to_inject_into_system_prompt` /
`skills_to_expand_at_start` are allowed (supersets — rejected otherwise with
`fork_config_change_not_allowed`); the added skills ride the fork inbound
payload and load at the context tail. A fork without config inherits the
source's overlay verbatim. See
[decision](../../../../docs/decisions/runtime/config/2026-09-10-preset-in-config-overlay-fork-cache.md).

The POST receipt adds `accepted=true`, `execution_observed=false`, an observed
availability reason, and `observed_at`; `id` identifies the committed agent.
The gateway commits the row, fork marker if present, and first prompt in one
transaction before forwarding a `spawn-launch` op. The runner validates and
publishes a repeatable wake; it does not insert a new prompt or terminate the
row on launch failure. The gateway reads the created row after the ops reply.
A 201 says the launch request was accepted and the first prompt is pending;
no agent-host turn or first
message claim is synchronously confirmed. The host-down reason comes from the
existing machine status probe, and a recent admission refusal comes from the
agent's durable admission observation. Exact host boot exceptions remain in
machine diagnostics. If the post-launch availability read fails or the created
row is unavailable, the receipt still returns 201 with
`reason=unknown` and a fresh `observed_at` because row creation and the launch
reply have already succeeded.

If the forward fails after creation, the gateway conditionally records a typed
launch failure on the row and responds 502 `agent_launch_failed` with
`agent_id`, actual `state.status`, projected availability, and a legal
`retry_launch_path` pointing to the guarded route. The browser selects that
committed agent. `POST /api/keyed/v1/agents/{id}/retry-launch` requires an explicit
observed prior attempt from an authenticated operator. It fixes one new attempt in an
immutable receipt and reconciles only that attempt's wake; replay cannot rotate
another attempt or insert another inbound. The old unversioned retry route is
removed. See [Guarded launch retry acceptance](../launch-retry.md). Admission racing a failed
forward wins and produces an accepted receipt. A failure-state DB read/write
outage still returns the committed ID with an unknown state. Every creation
carries an `Idempotency-Key` and `Idempotency-Scope: principal-v1`, which binds
the key to the authenticated principal namespace. The immutable request hash and
key commit as an `agent_creation_snapshots` record with the agent row, the fork
marker and first prompt. Concurrent retries serialize the same birth, return its
existing ID, and recover a still-unadmitted launch using its committed attempt
and config. Receipt lookup precedes mutable model and fork validation.
Reusing the key with changed request data returns 409. Creation snapshots are
never pruned. A replay never
launches an agent that has since been admitted or released. The SDK supplies
one key per creation call and reuses it for every retry, including an ambiguous
outcome; the replay returns the original birth.
A creation request must supply a nonblank `prompt` and its `prompt_source`
together, or omit both. A mismatched pair returns 422 before committing a birth.

The runner accepts only `spawn-launch`, with a required UUID
`launch_attempt_id` matching the committed row and local placement. Runner
launch payloads reject `prompt`, `prompt_source`, `label`, and unknown fields.


Guarded creation: [Guarded Agent Creation](../guarded-creation.md).

`gateway/tests/test_agents_endpoints.py` exercises HTTP routes with real database
rows and in-process home-runner operation dispatch; it starts no host task.
Its unknown post-commit launch failure case overrides the normal dispatch
fixture at the forwarding boundary and checks that the response retains the
committed identity and CORS headers. This is request/receipt evidence, not proof
that an agent turn started.

## Agent visibility

Creation accepts an optional Boolean `display_to_user`. An omitted or null
value defaults to visible for interactive user credentials (`cluster_bearer`,
`user_session`, `trusted_network`, and managed browser sessions
`machine_session:runner`) and hidden for machine API tokens and agent tokens.
The Python SDK sends its visibility choice for both spawn and fork. Its
default is `false`, including with interactive credentials. A value matching
the credential's default preserves the legacy keyed request hash. An override
participates in the hash.
On a database awaiting the forward migration, births and reads use `true`.
Applying the migration starts existing rows at `true`.

An authenticated user chat or interrupt (including managed browser sessions
authenticated with `machine_session:runner`) promotes the agent in the same
transaction as the accepted input. User question answers and upload messages
also promote it. Machine API tokens, agent messages, and framework notes leave
visibility as stored.
The gateway publishes its usual agent update after a promotion commits.

Directory, live roster and detail reads return the flag. The directory applies
an optional `display_to_user=true|false` filter before paging, with both values
included by default. `meiva agents get` and `meiva agents ls` show the flag.

`PATCH /api/agents/{id}/visibility` accepts a JSON Boolean `display_to_user`.
It returns the effective visibility and `supported: true`. A changed value
publishes `agent_updated` after commit.

`POST /api/agents/{id}/release` forwards to the agent's home runner. Its agent
host drains the turn, closes the resident runtime, fences existing PTY sessions
and cancels its unfinished schedules. It uses the sampled session cutoff to
fence shells before taking the PostgreSQL row lock. The release transaction
rechecks placement, runtime ownership and the cutoff. It settles pending and
claimed inbound rows as `done` with
`consumed_without_execution: true` and `released: true` in their audit payloads,
and clears any active recovery breaker halt (`permanent_reject_streak`,
`last_permanent_reject_reason`, `recovery_halted_at`, and the breaker-owned
suppression window).
The agent stays idling with its checkpoint, workspace and inbox history. New
inbound can wake it. `hide` applies the visibility change in the same transaction.
An optional message is passive and reaches the agent on a later wake. Historical idle rows are eligible.
