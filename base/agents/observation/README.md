# Agent observation evidence

`base/agents/observation/` (`snapshot.py`, `roster.py`) projects existing
`machine_probe.last_probe_at` into list and inspector responses. A machine
probe only observes machine reachability. Its deadline uses the existing
heartbeat cadence and consecutive-failure window, shared with the writer.
The liveness merge preserves the actual probe timestamp; absent probes remain
unknown rather than gaining a synthetic successful observation.

Lifecycle remains running, idling, or terminated. A probe does not prove
ownership: this slice reports runtime owner as unknown until a
generation-bound ownership contract is available. Execution
progress and `last_active_at` are not heartbeats. UI renders observation age
and absolute deadlines using its existing clock, without extra network probes.
The existing per-row minute timers remain; no additional list timer is added.

`AgentAvailability` is a separate creation/start observation on `AgentCard`
and `AgentSnapshot`. The heartbeat status probe retains its existing
`agent_host_online` verdict in `machine_probe` without changing what that probe
means. A host verdict is fresh for two 60-second liveness intervals; a durable
per-agent last admission (`last_admission_at`) is fresh for five minutes. Both
clocks must be fresh before reporting `admitted`. A fresh host-down verdict
takes precedence over older admission history. A fresh host-up verdict with no
admission means `awaiting_admission`; missing or stale evidence is
`unknown`. `observed_at` is when this projection was evaluated and `evidence_at`
is the source observation time. `admitted` means the ownership row was claimed,
not that a message was claimed or a turn completed. Lifecycle `status` is
unchanged.

`agents_meta.last_launch_failure_reason` and `last_launch_failure_at` hold a
per-agent failed dispatch observation (`launch_unreachable`, `launch_rejected`,
or `launch_unknown`). For a nonterminated row it takes precedence over host
probe evidence and does not expire silently. The paired fields clear on a
successful dispatch for the same `last_launch_attempt_id` or in the same
transaction as a host admission. A delayed failure response cannot
replace a newer attempt or admission. Cards and detail expose the same typed
reason and timestamp while lifecycle status remains `idling`.

Inspector `shells_available=false` means the runner observation failed;
`true` with an empty list means a successful empty result. Missing availability
from older servers is unknown. Known RPC failures emit a bounded-reason metric
and a warning; malformed results and database errors are not converted to empty
successes.

Selected-agent detail exposes optional `last_launch_attempt_id` from metadata,
so guarded retry callers can submit the exact observed UUID. It is an attempt
identity, not admission or execution evidence; older details may omit it.

## Harness identity

Cards, directory rows and selected detail expose the required `harness` enum
directly from `agents_meta.harness`. It is the harness the agent runs on now (changed only by a harness switch), not a model or an
availability inference, and does not depend on catalog access. Missing or unknown
wire values fail validation. The frontend uses it to name the running harness
and keep native-only prompt display out of external transcripts.

## How the harness session ended

Cards and snapshots also carry `harness_exit_code` / `harness_exit_at` from
`agents_meta`. The code is three-state and the column comment is its only owner:
`NULL` = still running or never recorded, which includes every agent on the built-in
loop (no CLI child, so never a fake `0`); `0` = the child exited normally; non-zero =
it exited abnormally. `harness_exit_at` is when the host read it, after the child was
reaped. Nothing here changes lifecycle state — a crashed CLI and a finished turn still
look the same in `status` (task #5616).

Snapshots (`AgentSnapshot`) also carry `last_turn_fatal_at` and `last_turn_fatal_reason`
when a hosted turn crashes (`stamp_turn_fatal`), holding the sanitized, bounded summary of
the most recent fatal turn error until a completed turn, normal self-termination, or
resurrect clears it (task #7348).

Directory cards and snapshots carry the recovery breaker's `permanent_reject_streak` and
`last_permanent_reject_reason`. At the halt threshold the agent is stopped after a permanent
provider rejection or an external-harness halt (`quota_exhausted`, `turn_stalled`): nothing
automatic wakes it, and a new chat or an operator restart resumes it
(`base/agents/recovery/breaker.py`). `meiva agents ls` appends `[halted: <reason>]` after
the agent's label, while `meiva agents get` prints the `recovery halted` diagnostic.

## Agent capability projection

Model projections take an explicit `default_model` value from their caller.
Cards and snapshots resolve overlay pins over birth pins, using the caller's
current default only when neither map pins a model. They share
`snapshot.agent_supports_vision`, including registered withdrawal resolution.
A healthy catalog retains the existing capability policy: registered model
metadata, then plugin-prefix vision, then text-only when no prefix matches.
This read does not impose spawn admission or credential checks on historical rows.

`supports_vision` is required and nullable on both wire projections. With an
unavailable catalog it is null, not false, and no default model is guessed or
read. Stored map structure and model-pin types are checked before this branch;
database failures and lifecycle/observation enum validation still propagate.
Unknown capability does not change agent status, ownership evidence, pagination,
or the live roster's ancestor closure. A missing agent is still missing.

Agent cards and snapshots share overlay > birth > live model resolution. A missing
catalog makes only the resolved model fields null — `supports_vision`, and the card's
`llm_model` / `reasoning_effort`; it cannot hide malformed stored model pins, database
errors or invalid agent enums.

Cards also report the two facts a reader needs before opening the inspector:
`llm_model` (the pin, else the caller's default, settled one hop past a registered
withdrawal) and `reasoning_effort` (the pin, else that model's own tuned default, read
through `registry.resolve_setting` — an unset effort is a value, never a blank).
Both are required and nullable, both come from the same pins the capability
projection uses, and a harness-provided model id the catalog does not know keeps
its pinned effort and reports it under its own name.

Database read failure in `agent_model_target` retains its separate historical
contract: it logs the error and returns the caller's explicit fallback. That
execution lookup requires a complete catalog; it does not use nullable metadata.

Agent cards carry `has_pending_question` (an unresolved row with a question) and
`has_unread_user_messages` (a delivery past the agent's seen position); there are no
counters. The roster and directory compute both without returning the question bodies.
The agent snapshot additionally lists the unresolved questions in
`questions_awaiting_response`.
