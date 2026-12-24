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
- **The whole answer comes before the first change.** Without exactly one Host in it, with a label twice,
  or with a definition that is for another label or home, nothing is stopped, switched or written. Any
  other service whose definition cannot be made is left as it is and listed as degraded, by a start and
  by an update
  ([only the core can fail a Host](../processes/startup/2026-12-24-only-the-core-can-fail-a-host.md)).
- **An operation goes by one reading of `host.json`.** The Host reads the file itself when it starts, and
  an update may first wait minutes for turns to end. An activation therefore compares the file again
  before it stops the first service, and refuses if it was edited. Once the Host answers, a start and an
  activation check that it does so on the port they rendered and that the file is still the same; if not,
  they fail and ask for a stop and a start.
- **What is installed says itself whose it is.** A service belongs to this Host if its definition runs a
  launch script of this Host home. A stop, a start, an activation and the status look for these every
  time; none of them derives a label or a port from `host.json`, and the root keeps no record of what it
  started. An edit, also one followed by a restart of the root, therefore changes neither what is
  stopped nor what is reported. Any other service is never stopped, replaced or removed, and a label
  that it has is refused.
- **The Host is the supervised process**, with the port on which that process answers and the commit it
  names. A start succeeds, and the status calls a Host healthy, only if this is the release that
  `current` names and it takes turns.
- **`current` moves only while no Host runs**, and a definition is written only while its service is not
  loaded. So wherever something is interrupted, the definition of a loaded service is what it runs with,
  and no two Hosts run beside each other.
- **A start does not touch what runs.** If a running service has other settings than `host.json` gives
  now or runs from another release, or the Host was asked to stop, the start refuses and names it. The
  user stops first. `meiva stop` and `meiva start` lead back to the active release from every
  interrupted state.

## Alternatives rejected

- **Rendering in the root at each start.** A second place that knows the definitions, and in an update
  still the code of the release before.
- **Switching `current`, letting the root restart from the new release and start the services there.** The
  request that the update waits for would end with the old root, and a second protocol would have to
  carry the result.
- **Starting and judging the services in the new release's process as well.** Stopping, switching and
  reloading belong together in one process that can say where a failed update stopped. What the root
  needs from the new release while it runs is only `/healthz` with its commit.
- **Remembering what was started**, in the root's memory or in a file. Memory is lost with the root's
  process, which then took an edited `host.json` for what runs; a file is a second account of what the
  definitions already say, and can be half written.
- **Restarting services whose settings changed on `meiva start`.** A start would end running turns.
- **Watching `host.json`.** A half-edited file would restart a host.
- **Handing the Host the settings that the operation read.** Closes the gap below, with a second way for
  settings to reach a Host that launchd's own restarts would not use.

## Consequences

- An edit of `host.json` takes `meiva stop` and `meiva start`. An edit alone changes nothing, also after a
  reboot, when launchd loads what is installed.
- An edit that is undone between the start of the Host and its first answer, and that kept the port, is
  not noticed: the Host then runs with what the file said for that moment, until its next start.
- The root's own definition is written by `meiva root install` only: replacing it means unloading the
  process that does it.
- A release from before this decision gives no such answer. A newer root refuses to start or activate
  one and changes nothing; going back to it is by hand
  ([runbook](../../../conventions/runbook.md)), and its own root then starts what is installed, so the
  definitions and scripts from before the update have to be put back.
- How a definition names its launch script, its home and its sidecar is read by roots of other releases
  and cannot change.
- An update keeps the Host down for as long as the old one takes to end, as before; if it fails after
  that, the Host is stopped and no longer an old one that takes no turns.
- New checks of whether a started service works still apply from the update after.
