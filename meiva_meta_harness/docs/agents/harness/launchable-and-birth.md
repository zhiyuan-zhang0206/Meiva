# Launchable harnesses and the birth gate

Split out of [Agent harness identity](harness.md),
which owns the value set, birth and restart switching. This
node owns what happens when the release has no launcher for a stored harness:
the birth refusal and the gates that keep an unlaunchable row inert.

## No launcher, no birth

Recording a value nobody can honour would make the column a claim about a runtime
loop that is not running — and the agent could not run until someone switched it
onto another loop. `LAUNCHABLE_HARNESSES` (derived from `launchable` in
`HARNESS_ADAPTER_FACTS`) names the harnesses a launcher exists for. The
host-local birth path resolves the child harness and validates its local
provider launcher before committing the child registry row; a harness with no
launcher is refused and no child row is written.

## Rows on an unlaunchable harness

Stored rows keep their value and stay inert: the host refuses to start a turn
or launch a session on a harness outside `LAUNCHABLE_HARNESSES`, so no built-in
loop runs under an external label. Adding a launcher back means marking its
adapter facts row `launchable`. Ending one in the meantime needs a force
terminate — a graceful terminate is applied inside a turn the row cannot get.

A launchable harness is not a working one: the wake gate says the release has a
launcher, and the session itself is what fails first if the CLI or its SDK is
missing (`meiva_harness/agent/graph/docs/harness-turn.md`).
