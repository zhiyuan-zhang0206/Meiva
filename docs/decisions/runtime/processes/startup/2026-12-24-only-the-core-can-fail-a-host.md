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
   SDK socket and the control port. An error there ends the Host, loudly. The table below goes through
   every step before the control port opens.
2. **Everything else is a side service** and starts through `SideServices`: shells, user sends
   (`attention`), the copies of the built-in skills, the token of local sessions, the directory of new Agents, schedules, built-in schedules,
   balances, webhooks, aliases, the browser listener and the listener for other Hosts. `SideServices` owns
   the one task, the one retry (it doubles, up to 15 seconds) and the one state of each. The state says
   whether the service works **now**, not whether it once started: a loop raises what stops it, and what is
   only opened is checked again every 5 seconds.
3. **What a side service cannot do is refused, never pretended.** While the shell store is closed a
   shell call is refused with the reason, and a move of an Agent is refused before it stops anything. A command that
   ends meanwhile is reported when the store opens. A schedule scope whose earlier runs could not be
   looked through starts no script, and a schedule whose run does not end starts no other.
4. **An Agent whose database does not open is left out alone.** `HostLocalWrites` is the only way to an
   `agent.db` and refuses such an Agent, so no later code reads or writes a file of another version.
   This holds however many they are. When a release opens none of the databases there are, the Host still
   serves and says so, and the update that installed the release fails and lists them.
5. **Degraded is always visible and never a failure.** `/healthz` answers 200 when the core serves and lists
   `side_services` and `unstarted_agents`. An update, a start and `fleet status` fail only for the core.
   They list the rest line by line, together with Web, sidecars and bridges. The core is looked at once
   more at the end: a Host that is not installed, that ended meanwhile or that serves another commit is
   a failure, never a degraded service. The Host is known by the `name` and `home` it answers with;
   anything else that holds its port is not it. An update asks the same of the Host after its restarts
   and at its very end (`host_deploy/host_check.py`).
6. **The schedule engine is called from worker threads only.** A fire holds its lock while the event loop
   delivers the message, so waiting for the lock on that loop would stop the Host. The lock refuses it.

## Every step before the control port opens

| Step, in order | | Why |
| --- | --- | --- |
| home, log, SQLite version, instance lock | core | two Hosts on one home would write the same databases |
| `host.db`: migrate, registry, identities, aliases, balances | core | every message is routed and admitted by it |
| `host.json`, credentials, `meiva.token` | core | configuration: who this Host is and who may talk to it |
| list of peers and the cluster token | core | configuration: delivery and aliases go by the list, and a Host that took itself for alone would give out numbers twice |
| spec files an earlier Host left | core | they lie in the Host's own home; one that cannot be deleted is skipped |
| each `agent.db` | that Agent | 4 |
| `runtime-overrides.sqlite3` | core | an Agent on the wrong harness is worse than none; a row that cannot be read leaves out only its Agent |
| built-in skills of the release, price book | core | an unreadable one means an incomplete release |
| each Agent's old process, session, workspace and provider | that Agent | left out with the reason |
| SDK socket | core | the tools of every turn |
| moves that are not finished | core | read from `host.db`; an Agent must not run on two Hosts |
| read-ahead of the Agent list | not core | an error is logged; the list reads again |
| copies of the skills in the homes of Meiva and the harnesses | side service `skills` | an Agent works without them. Copied once in a Host's life, then only looked at: copying again would undo what a user edits |
| user sends (`attention`) | side service | only statistics |
| `local-mcp.token` | side service `local sessions` | only sessions that the Host does not run |
| directory for new workspaces | side service `new Agents` | the Agents there are have theirs |
| shells, schedules, built-in schedules, balances, webhooks, aliases, browser, other Hosts | side service | no turn waits for them |

The first check of the four that are only opened is awaited, for at most 2 seconds each, so that whoever
sees the control port answer also finds the token.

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
