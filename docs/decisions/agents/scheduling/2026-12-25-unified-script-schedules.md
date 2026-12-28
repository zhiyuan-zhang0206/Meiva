# Unified Script Schedules with `ScheduleRunResult`

## Context

[The 2026-12-24 decision](2026-12-24-agent-script-schedules.md) restored Python `script=` on
`AgentSchedule` over the single `HostScheduleEngine`, keeping scripts and `runs.json` in
`<workspace>/schedules/<id>/` with no `agent.db` schema change. Scripts could avoid waking an
agent when nothing changed, yet they still had to call `meiva.agents.send_message` and
`meiva.schedules.cancel` imperatively over the host SDK socket. In addition, the engine had no
per-host script concurrency cap and no consecutive-failure circuit breaker for agent scripts, and
local bridged sessions (`/mcp/local`) could not create script schedules at all.

## Decision

This builds directly on the 2026-12-24 layout (keeping `<workspace>/schedules/<id>/run.py` and
`runs.json`, with zero `agent.db` or `host.db` schema changes) and adds four capabilities:

- **Typed `ScheduleRunResult` contract.** `base/api_contracts/host/schedule_capability.py` defines
  a strict, frozen Pydantic model exported as `meiva.schedules.ScheduleRunResult`:
  - `action: Literal["continue", "stop", "cancel"] = "continue"`
  - `message: str | None = None` (validated non-empty when present)
  - `note: str | None = None`
  - Factories: `.noop(note=None)`, `.wake(message, *, stop=False, cancel=False, note=None)`
    (`stop` and `cancel` are mutually exclusive; `message` must be non-empty), `.stop(note=None)`,
    and `.cancel(note=None)`.
- **Thin runner with zero magic exit codes.** `HostScheduleEngine` launches scripts through
  `python -B -m meiva_meta_harness.agent_host.invocation.host_schedules.script_runner run.py`
  (keeping `-I` for `NodeSchedule`), passing `MEIVA_SCHEDULE_RESULT_PATH` pointing at a private
  per-run file under `<work_root>/.results/<uuid>.json`:
  - If the script's last top-level `def run` (or `async def run`) can be called with zero
    arguments (no required positional, positional-only, or keyword-only parameters — e.g.
    `def run() -> ScheduleRunResult:` or `def run(opt=1) -> ScheduleRunResult:`), the runner
    imports the module as `__schedule__` (so an `if __name__ == "__main__":` test block does not
    double-run), requires a synchronous callable returning a `ScheduleRunResult` (raising
    `TypeError` otherwise), and atomically writes the JSON result with mode `0o600`.
  - If the script has no zero-arg top-level `def run` (including all release built-ins and
    imperative scripts, whether they import `from subprocess import run` or define helper
    functions with required parameters such as `def run(a, b)` or `def run(*, cmd)`), the runner
    executes it as `__main__`; exit status 0 without a result file is equivalent to
    `ScheduleRunResult.noop()`.
  - `stdout` and `stderr` go exclusively to `latest.log` and are never parsed as control output.
  - Any non-zero exit, timeout, interruption, read error, or invalid result JSON ignores the
    result file completely and settles as `failed` (or `interrupted`), never waking or cancelling.
- **Wake target resolution and atomic settlement.** Script schedules may now optionally carry
  `target_agent_id` / `target_agent` (already permitted by `SCHEDULES_DDL`'s existing `CHECK`
  constraint when `message IS NULL`). `ScheduleRunResult.wake(message)` resolves its receiver in
  order: `row.target_agent_uuid` -> owning agent UUID (`AgentSchedule`) -> `creator_uuid_of(row)`
  (`NodeSchedule`). If none exists, or if inbox delivery fails, the run settles as `failed`
  without stopping or cancelling the schedule. Otherwise the run is recorded `succeeded` (with
  `note` preserved in the run record) and `stop` or `cancel` commits in one transaction.
- **Runtime guards.**
  - **Per-host concurrency cap:** `HostScheduleEngine.max_concurrent_scripts` defaults to `6`
    (validated `>= 1`). When active script runs reach the cap, additional due scripts remain due
    for the next tick without advancing `next_fire_at` or recording an error; message schedules
    are unaffected. Finishing a script calls `wake()` to drain deferred work promptly.
  - **Agent script circuit breaker:** After `5` consecutive `failed` runs on an `AgentSchedule`
    script (ignoring `running`, reset by any `succeeded` or `interrupted` run), the engine
    sends one idempotent `:circuit_open` notice, then disables the schedule and records the breaker
    reason in `last_error`. While the owner cannot be told, the schedule goes on and its next
    failure tries again: a disabled schedule has no later failure that would report it.
    `NodeSchedule` rows are never auto-disabled by the breaker.
  - **Pure decision boundary:** Outcome parsing, wake target resolution, concurrency throttling,
    and circuit-breaker counting live in the `strict` pure module `host_schedules/script_result.py`.
- **`/mcp/local`-only script creation.** Remote `/mcp` (`Door.CLOUD_MCP`) keeps
  `CreateScheduleQuery` (strictly message-only, `allow_script=False`) so remote OAuth clients can
  never submit Python code. Only `/mcp/local` (loopback with the machine token, matching
  `claim_identity`) replaces `create_schedule` with `CreateLocalScheduleQuery`, accepting either
  `message` (requiring `target_agent`) or `script` (with optional `target_agent`) and passing
  `allow_script=True`.

## Alternatives rejected

- **Moving agent scripts to `state/agent-schedules/<uuid>/<id>/` and adding `schedule_runs` to
  `agent.db`.** Reverses the 2026-12-24 decision, bumps `AGENT_DB_VERSION`, breaks rollback
  compatibility, and loses workspace portability on agent transfer for no functional gain.
- **Exposing `script` on public `/mcp` (`Door.CLOUD_MCP`).** Grants arbitrary code execution as
  the OS user to remote OAuth MCP clients.
- **Parsing `stdout` or using magic exit codes.** Collides with libraries and normal CLI output.
- **Inspecting `"run" in module.__dict__` without checking the AST.** Would accidentally invoke
  imported helpers such as `from subprocess import run`.

## Consequences

- Zero database schema changes and zero migration downtime; rolling back leaves stored rows intact
  (older engines run scripts directly and ignore `ScheduleRunResult` files).
- Existing built-in `NodeSchedule` scripts (`harness-cli-update`, `claude-auth-keepalive`,
  `memory-sync`) and imperative agent scripts require zero changes.
- `/mcp/local` callers now create `host.db` (`source="machine"`) script schedules that `list_schedules`,
  `get_schedule`, and `manage_schedule` can immediately inspect and manage; public `/mcp` remains
  message-only and never exposes script text.
