# The old harness process ends before the session resumes

## Context

A `claude` whose Host is killed does not notice until it reads the end of its input, and it reads
that only after its turn. It can go on running, finish its command and write into the session that
the next Host has already resumed. Two processes in one session can do the same work twice.

What stopped an old process before this decision:

- **Antigravity:** a record of its process, which the next Host stops.
- **Codex:** only its own reaction to the end of its input. Nothing waited for it.
- **Meiva Harness:** the same: it interrupts its turn at the end of its input, and a tool that is
  slow to stop holds it. Nothing waited for it.

## Decision

1. **One record for every harness.** The Host records PID, start time and process group of the
   harness process before the session gets its first input, and removes the record when the session
   has closed.
2. **Stop, then speak.** The next Host stops the recorded process and all its descendants before it
   reads the session's record, writes the stop note or opens the session. Children that lead their
   own session, as the commands of `claude` do, are found through their parent.
3. **Only an exact match is touched.** If the PID has another start time, the process is not ours: it
   is left alone and logged. Nothing is searched by name, so a `claude` the user started is never
   a candidate.
4. **A process that cannot be stopped keeps the session closed.** The timeline names its PID, the
   messages wait, and the next message tries again.

## Rejected

- **An own process session for every harness,** as Antigravity has. Launchd stops what is left in the
  group of a Host that died; a harness outside that group would run on until the next Host starts.
- **Waiting for the old process to finish its turn.** Its output reaches nobody, and its next step
  may be one the user has already withdrawn.
- **Finding leftovers by command line or working directory.** That can match a process of the user.

## Consequences

- A Host that starts stops the old processes of all its Agents at the same time, and no Agent opens
  before that is done. A process that does not react takes about five seconds.
- A command whose harness already ended has no recorded parent left. It is not found, and the stop
  note's advice to check for background commands still covers it.
- Between the start of a process and its record there is a short window. The process has no input
  then, so it ends at the end of its input without doing anything.
