# Permissions onboarding

The gate's domain lives in `meiva_meta_harness/host/permissions_helper/grants`. This module is
the wiring a real host needs: the helper client (None where the platform has no
helper, so there is nothing to check), the closed `HELPER_CHILD` process environment, a scratch
directory, the account home and the record path, carried together as
`GateHost`. It reads nothing of the process: each caller that runs the gate
(`meiva permissions`) describes its host
with `gate_host(home, user_home, environ, helper, timers, python)` from the facts it holds,
and hands the passes a clock (the instant they stamp) and a run id (the name of the
probe children's files). Its `timers` are the waits: the monotonic reading each
deadline is set from and the sleep between polls of a child's result file, so a test
that passes manual timers spends no real time.

## Every run asks what is still undetermined

The onboarding pass runs the same probe every time, so an install, a restart
and a manual verb behave identically; only the ask set differs. A host whose
helper predates `request_grants_v1` keeps the checklist and loses the automatic
ask: `onboard` reports that in `diagnostic` and asks the folder rows. The helper
raises each desktop dialog at most once per process, so a later pass over an
unanswered row re-reads the state and reports it rather than re-interrupting the
user; see the authorization model.

`request_grants` covers Screen Recording and Accessibility, the two grants a system
dialog can still raise for this helper.

## Build freshness and grants

`meiva permissions status` reports build freshness separately from the grant
check. A complete checklist can still show an outdated helper. Run
`meiva permissions update-helper` to rebuild the independent LaunchAgent with
the same certificate. A healthy, current helper stays running.

`meiva permissions restart-helper` prints guidance for a grant already recorded
by macOS that the running process has yet to pick up. It does not change jobs.
