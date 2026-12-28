# Moving an Agent to another machine

`meiva agents transfer <agent> --to <machine> --message <reason>` moves an Agent with its history
from the machine it runs on to another one. The command can be given on any machine; it runs on
the Host the Agent is leaving. It either succeeds or says why not. Dropping the command does not
stop the move.

The command line is the only way to move an Agent; the web app has no control for it.
Until a move is finished, the roster lists the Agent on the Host it is leaving, with `moving_to`.

## What moves

The Agent's database (conversation, inbox, schedules), its workspace, its harness directory, the
session records its Claude Code and Codex CLIs keep, and its runtime settings. The Agent keeps
its UUID and its [number](../../lifecycle/docs/host-registry.md#fleet-aliases), which the target
records as it registers the Agent. On the target it reads a notice with the old and new workspace paths, the shells that
were stopped, and the `--message`.

Shell processes do not move; they are stopped. Browser tabs the Agent opened on the source need
no handling: the 24-hour expiry sweep closes them.

The source keeps what it sent under `<host_home>/state/moved/<transfer_id>`.

## What cannot move

The command refuses, and nothing changes, when:

- the target is unreachable, runs another commit, lacks the Agent's CLI or model, or has too
  little free space;
- the Agent is an attached or cloud client's, or has used Antigravity;
- its workspace is outside the Meiva home, or shared with another Agent;
- Claude Code would keep the session records of another Agent's workspace in the same directory:
  it names that directory after the path with every character but letters and digits replaced;
- its workspace, or another directory or file that would be sent, is a symlink.

Sockets, pipes and devices are left out of what is sent.

A turn in progress is stopped. If the move then fails, the Agent is told and continues where it
was.

## Order and commit

1. The source checks, stops the Agent's lane and shells, and stops writing its database.
2. The target pulls the bundle and verifies every file.
3. The source records `moving` in the Agent's registry row. **This is the commit.**
4. The target places the files and then registers the Agent.
5. The source archives its copy and removes its registry row.

Until the target has registered the Agent, it does not open the files it placed: asked again after
a failure, it recognises them by their content. A registered Agent's schedules are read at once.

Before the commit, any failure leaves the Agent running on the source, and the source has the
target remove what it received. If the target cannot be asked then, a completely received copy
stays there. A Host start removes what a killed Host was still sending or receiving.

After the commit, the source does not run the Agent, also across restarts, until the move is
finished or cancelled.

## A move that is committed but not finished

The command says so, and the CLI prints the command that finishes it; the source Host logs it
when it starts. Run that: it takes the message the move was committed with, so `--message` is not
needed. It is safe to repeat: a target that already has the Agent answers that, and touches no
file.

If it keeps answering that the target "has neither the Agent nor the transfer", the target
refused earlier and that reply was lost, or what was sent has been removed. The Agent can then
only stay:

```
meiva agents transfer <agent> --cancel
```

The source asks the target, and only the target. The target records each transfer it accepts,
in the same transaction that registers the Agent, and keeps that record after the Agent has moved
on; an Agent registered there counts as accepted too.

- Accepted: the cancel is refused, because the Agent has moved. Run the move again to finish it.
- Not accepted: the target records that it never will, so a late request cannot take the Agent.
  It removes what it had received, also what it had already put in place, and the saved runtime
  and shell numbering it had written ahead of the registry row. What was changed in place since
  stays, and the command names it. The source then runs the Agent again.
- The target does not answer: the cancel fails and names it, and nothing changes.

## Code

`agent_host/moving` holds both sides (`source.py`, `target.py`) behind the `Target` protocol of
`contracts.py`; `fleet/moving.py` carries it between Hosts and serves the command;
`deploy_tools/composition/moves.py` wires it into the Host.
