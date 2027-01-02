# A host can keep idle sessions of a harness open

Status: decided 2027-01-02 by the project owner.

## Context

The host closes a harness session after 30 idle minutes. The next message then waits for the CLI to
start and load its conversation. An `agy` process also tells its model on every load that a server
restart stopped its subagents and background tasks, even when it had none. An Agent repeated that to
the user as a fact.

## Decision

- `harness_keep_open` in `host.json` names, per harness, how many sessions stay open past the idle
  limit. It is a limit on one machine's memory, so each host sets its own. The default is 0.
- Every open session of the harness counts. Beyond the number, the idle sessions past the limit
  close, the longest unused first. A session with a turn or background work is never closed for it.
- It is one rule over all lanes, `resident_policy.evictions`. Each lane still closes only its own
  session.

## Rejected

- **Keep a session open while its Agent has a Meiva schedule or a running child Agent.** Both run
  outside the process and lose nothing when it closes, and an Agent with a standing schedule would
  never release it.
- **Explain the notice of `agy` in the Antigravity prompt.** The owner chose to have fewer restarts
  instead of more prompt text. The notice still comes after a real restart or an eviction.

## Cost

Each kept session is one idle CLI process; an `agy` process measured 140 to 260 MB. An older release
refuses the key, so remove it from `host.json` before going back to one.
