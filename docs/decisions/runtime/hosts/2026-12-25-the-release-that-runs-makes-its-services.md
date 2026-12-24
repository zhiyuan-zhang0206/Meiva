# The release that runs makes its services

## Context

The definitions of a host's services, launchd plists made from `host.json`, were written during an
update and nowhere else. `meiva start` loaded what was installed. Changing a port or a proxy in
`host.json` therefore needed a whole update, and `meiva-root` itself read the file only when it started.

The update made them with the code of the root, which is still the release before. A new release that
changed a definition, a launch script or the set of sidecars got it one update later.

## Decision

- **Only the release that is about to run makes the definitions**, with its own interpreter and code and
  from `host.json` as it is at that moment. `render_host_units` asks it, through its
  `host preflight`; staging uses the answer as a check, activation and every start install it. The answer
  holds the definitions, the launch scripts and why a definition could not be made. It crosses
  releases: fields may be added, none may change its meaning.
- **The whole answer comes before the first change.** Without a definition for the Host, nothing is
  stopped, switched or written. Any other service whose definition cannot be made is left as it is and
  listed as degraded, by a start and by an update
  ([only the core can fail a Host](../processes/startup/2026-12-24-only-the-core-can-fail-a-host.md)).
- **A start does not touch what runs.** If a running service has other settings than `host.json` gives
  now, the start refuses and names it. The user stops first.
- **The root keeps two readings apart.** What the services were started with is used to stop them and
  to read their state; a start, a staging and an activation read `host.json` anew. A broken file takes
  neither the stop nor the status away.

## Alternatives rejected

- **Rendering in the root at each start.** A second place that knows the definitions, and in an update
  still the code of the release before.
- **Switching `current`, letting the root restart from the new release and start the services there.** The
  request that the update waits for would end with the old root, and a second protocol would have to
  carry the result.
- **Starting and judging the services in the new release's process as well.** Stopping, switching and
  reloading belong together in one process that can say where a failed update stopped. What the root
  needs from the new release while it runs is only `/healthz` with its commit.
- **Restarting services whose settings changed on `meiva start`.** A start would end running turns.
- **Watching `host.json`.** A half-edited file would restart a host.

## Consequences

- An edit of `host.json` takes `meiva stop` and `meiva start`. An edit alone changes nothing, also after a
  reboot, when launchd loads what is installed.
- The root's own definition is written by `meiva root install` only: replacing it means unloading the
  process that does it.
- A release from before this decision gives no such answer. A newer root refuses to start or activate
  one and changes nothing; going back to it is by hand
  ([runbook](../../../conventions/runbook.md)), and its own root then starts what is installed.
- New checks of whether a started service works still apply from the update after.
