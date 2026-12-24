# Only its core can fail a Host

## Context

A Host did everything it starts in one sequence and one task group. Whatever failed there ended the Host:
a store of user sends that could not be opened, built-in schedules that could not be reconciled, a browser
port that another program held, the `agent.db` of a single Agent without a step to the release.
Messages and turns, which need none of these, stopped with it. The update command judged the same way, so
a web page that did not answer was a failed release.

Some parts had their own answer. The listener for peers had a retry loop, the balances swallowed
their errors, a schedule run that could not be recovered killed the task group.

## Decision

1. **The core is what every message and turn needs**: configuration and credentials, `host.db`, the
   store of runtime choices, the files of the release itself (built-in skills, prices), delivery, turns, the
   SDK socket and the control port. An error there ends the Host, loudly.
2. **Everything else is a side service** and starts through `SideServices`: shells, user sends
   (`attention`), schedules, built-in schedules, balances, webhooks, aliases, the browser listener and the
   listener for other Hosts. `SideServices` owns the one task, the one retry (it doubles, up to 15
   seconds) and the one state of each. A service says when it is up; an error is the reason it is not.
   There is no second place that catches errors to keep the Host alive.
3. **What a side service cannot do is refused, never pretended.** While the shell store is closed a
   shell call is refused with the reason, and a move of an Agent is refused before it stops anything. A command that
   ends meanwhile is reported when the store opens. A schedule scope whose earlier runs were not ended
   starts no script.
4. **An Agent whose database does not open is left out alone.** `HostLocalWrites` is the only way to an
   `agent.db` and refuses such an Agent, so no later code reads or writes a file of another version.
   When every Agent's database fails, the release is wrong, not the data, and the Host does not start.
5. **Degraded is always visible and never a failure.** `/healthz` answers 200 when the core serves and lists
   `side_services` and `unstarted_agents`. An update, a start and `fleet status` fail only for the core.
   They list the rest line by line, together with Web, sidecars and bridges.

## Alternatives rejected

- **`try/except` around each start.** It keeps the Host alive once, but nothing starts the service again,
  and each place decides anew what to log and what to show.
- **A process per side service.** The strongest boundary, but they share the registry and the stores of the
  Host, and most of them are a loop of a few lines. The desktop sidecars, which share nothing, are processes.
- **503 while something is degraded.** Every reader of the status code would again take a Host that serves for
  one that does not.
- **An exit code of its own for a degraded update.** Scripts would read it as a failure, which is what
  this decision removes. The status word, the lines and the summary carry it.
- **Retrying an Agent that was left out.** Its file changes only when someone changes it or the release;
  both come with a restart.

## Consequences

- A Host with a permanent defect beside its core stays up and says `degraded` in every status until someone
  acts. An Agent that cannot resume, or whose workspace is gone, is now in that list too.
- The control port opens after all side services are declared, so an answer of `/healthz` is never silent
  about one that was not looked at yet: it is `starting`.
- `degraded` is absent from a reply when there is nothing to list. A CLI of an earlier release refuses a
  reply that has it. The rollout uses the CLI of the newest release.
