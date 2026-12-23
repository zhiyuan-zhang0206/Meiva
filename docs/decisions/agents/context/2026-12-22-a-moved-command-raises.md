# A command moved to the background raises

## Decision

When `meiva.shell.run` moves a command that outlasts its foreground wait into a background shell,
it raises `meiva.shell.MovedToBackground` carrying the shell's id, log, pid and the output so far.
It does not return. An explicit `timeout` keeps killing the command.

## Rationale

Agents write sequences: `run("git rebase main"); run("git push")`. Before this change a command
past 30 seconds raised `TimeoutExpired`, so the second statement never ran. A return value would
let it run while the first is still working, and code that prints only stdout would show partial
output as the whole. An exception keeps the existing control flow and puts the full account of the
move in the tool result.

## Rejected

- **Return a tuple with `returncode=None` plus attributes.** `if rc:` reads None as success, and
  the sequence above goes wrong silently.
- **Make it a `TimeoutExpired`.** A caller that catches a timeout and retries would start a second
  copy next to the live one.
- **Run every command in a PTY session from the start.** It merges stdout and stderr and costs a
  login shell for each short command.
- **Start in the exec child's group and move later.** The operating system does not move a running
  process into another session's group.
