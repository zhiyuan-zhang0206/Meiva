# A Host start does not wait for its Agents

## Context

Before it served anything, the Host went through its Agents one by one and read each one's records twice:

- **Settling.** What the previous Host did not finish: a completed turn that never reached the
  timeline, a read input that must not be offered again, the note a stop owes.
- **Verifying.** The last completed turn must still be in the session's record. Otherwise the Agent would go
  on in a conversation that lost its end.

For the Meiva Harness the first reading is a `meiva-harness --records` process, 0.3 s each: 28 Agents
kept the web page and the API away for 10 s. For the external CLIs each reading parses the whole
session file, 2.7 s for the 94 used Agents of one Host, and it grows with every message. On
that Host 3 of the 94 had anything to settle. One Agent whose settling failed stopped the whole start.

## Decision

- **Settling is the first step of the Agent's delivery lane**, under the Agent's lock. The Host
  serves meanwhile. Nothing is offered to the Agent, and its harness is not switched, before the step is
  done. If it fails, only that lane waits, and the next wake tries again.
- **The database decides whether records are read.** An Agent has something to settle when a turn is
  open or an offered input belongs to no projected turn.
- **The record is verified when the first session opens**, once per harness and Host process. A
  failure is a refused open: the timeline says why and the input stays queued.
- **What only needs the database is still checked at the start**: a turn from another harness or another
  thread than the configured one keeps the Agent inactive.

## Alternatives rejected

- **Read the records of all Agents in parallel before serving.** Still grows with the number of
  Agents, and takes every core while it runs.
- **Settle in the lane without asking the database.** The start is as fast, but each restart then runs one process
  per Agent in the background to find nothing.
- **Settle when the first message arrives.** An interrupted Agent has to go on by itself, and its
  timeline has to show the end of its last turn to someone who only looks.
- **One `--records` process for all Agents.** It fixes one harness and leaves the growth.
- **Drop the verification and rely on the CLI's own refusal.** The CLI refuses a session it does not
  hold, but resumes one whose file lost its last turns.

## Consequences

- An Agent whose record is lost is listed as active after a restart. It says so in its timeline when it is
  next used; before, only the Host's log did.
- After a crash the timeline of an interrupted Agent can lag the start by a moment.
- A turn that an external CLI started by itself, and that ended in the instant before a crash, is projected at
  the next reading of that session and not at the start. The same holds for a Meiva Harness call whose
  booking failed.
- An input that was read, never finished and explained by a note stays without a projected turn. The records of
  such an Agent are read at each start, in the background.
