# A stopping Host has one deadline for all its sessions

## Context

launchd kills the Host 30 s after it asked it to stop. The lane of an Agent looked at the stop only
between two steps. A write that a harness did not answer, a start that hung or a harness that did not
exit held its lane until launchd killed the Host. Then no record was read, no Agent heard what was cut
off, and the harness could outlive the Host.

Four more gaps had the same cause: nobody owned the time while a session closes. A turn that the
harness started then took inputs that no note named. The mark of a turn the user had stopped outlived
its session, and turn names start again in the next one. A close that kept failing was tried again
every minute without a word to the user.

## Decision

1. **A stop does not wait for the current step.** The lane is cancelled at once and closes its session.
   Only a close or a harness switch that has begun is finished first, because half of one leaves
   nobody responsible for the session.
2. **A cancelled write is like any write without an answer.** Once the harness is gone, its record
   decides: an input in it was delivered, an input that is missing is offered again
   ([a gap holds only the inputs it names](2026-12-23-a-gap-holds-only-the-inputs-it-names.md)).
3. **One deadline for all lanes and steps**, counted from the stop signal
   (`invocation/host_runtime/serve/host_stop.py`). An interrupt waits at most until 18 s. Then the
   process tree of the harness is killed, which ends every wait for it. At 25 s the Host process
   leaves, whatever still runs: lanes, listeners, background tasks or the drain of its event loop. It
   logs that work was left and exits with code 1. The next Host settles the rest as after a crash.
4. **Only one place enforces it.** The composition starts one timer when the stop begins, on a thread
   of its own. No other wait of a stop has a limit for this. A Host that fails has the same deadline,
   from the moment its serving ends.
5. **The kill needs nothing that can be stuck.** It runs on threads of its own and uses the PID and
   birth that the Host kept in memory when it started the harness, not the database or the lock around
   it. It signals a group only when the harness leads one: some share the Host's group.
6. **One note names all inputs that the stop cut off**, also those of turns that began while the session
   closed. A stop by the user still removes only the inputs of its own turn.
7. **Settling a close forgets the mark of a stopped turn** in the same step.
8. **A close that keeps failing is reported once.** The lane tries on, at most 60 s apart. The fourth
   failure in a row writes one failed timeline item with the reason. Nothing follows when a later try
   succeeds. When the database refuses that item, the next failure writes it.

## Rejected

- **Treat a cancelled write as uncertain.** The user would have to send messages again that the record
  shows were never read.
- **A time limit for each step.** Their sum exceeds the 30 s, and a slow step takes the time of the
  steps that inform the Agent.
- **Let a lane give up at 25 s.** The Host cancels what is left on its loop and waits for it before it
  exits, so a lane that does not end when it is cancelled held the process again.
- **Cancel a close too.** A second close would have to find out how far the first one came.

## Consequences

- The Host needs up to 25 s for a harness that hangs, and as long for many of them.
- A compaction that a stop cuts off reports nothing. The user can ask for it again.
- The stop starts on the event loop. A synchronous call that blocks the loop also delays the kill and
  the exit; then launchd ends the Host at 30 s, and the next Host settles it as after a crash.
- A write that the exit cuts off never committed. When the database hung from the start of the stop,
  its cause is not recorded either, and the next Host reports an end without a clean stop.
