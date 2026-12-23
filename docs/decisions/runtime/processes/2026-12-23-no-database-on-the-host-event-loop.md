# The Host opens no database on its event loop

## Context

The Host serves every page, stream and peer from one event loop. Delivery lanes, prompt building and
some startup code opened SQLite databases on that loop. Nobody keeps a connection to an Agent's
`agent.db`, so each open creates the `-shm` file again. That normally takes about a millisecond. On a
machine with a busy disk one `ftruncate` in it took two seconds, and for that time the Host answered
nobody. Its peers have a four second limit for a roster, so the sidebar lost whole machines.

The opens were also many. A sweep woke 16 lanes a second, and each woken lane read its records:
40 idle Agents caused about 80 opens a second.

## Decision

1. **No code opens a database or waits for `commit_gate` on the event loop.** Lanes read and write
   through `LaneRecords`. One thread runs the steps of all lanes in the order they were asked, so an
   older state of a turn never replaces a newer one. `commit_gate` lets only one step run anyway.
2. **A committed input wakes its Agent; nothing looks for inputs.** Every write to an `agent.db` goes
   through `HostLocalWrites._transaction`. It compares the newest input before and after, and wakes
   the Agent after the commit when there is a new one. A writer cannot forget the wake and cannot
   send it before the row can be read. A lane that starts looks once by itself, which covers inputs
   that arrived before a restart.
3. **A lane looks again by itself only for what no event announces**: an input that could not be
   started (after 1, 2, 4 and at most 60 seconds) and the end of an idle session's time.
4. **What follows a commit does not depend on its caller.** Between a commit and the action it calls
   for, the caller can now be cancelled and the turn can end. Accepting a message that stops a turn and
   starting the stop, a runtime switch and a queued restart therefore run to their end
   (`to_its_end`); a cancelled caller is cancelled after that. Asking for the same stop again
   continues it. A stop changes the open turn only while the record still names that turn. A message
   that stops a turn does so in its own transaction, so no crash leaves one without the other.
5. **Tests hold the rule.** Every test that starts a real Host starts it under an audit hook that
   records each open on the loop, and fails when there is one. One of them sends a request to every
   entry of the browser listener and of the control socket, and fails when an entry has none. Another
   makes every open take two seconds and requires `/healthz` to answer within one.

## Rejected

- **One permanent connection per Agent.** The `-shm` file would stay, so opens would be fast, but the
  first one would still run on the loop. A Host has up to thousands of Agents and each connection
  holds up to three file descriptors. Closing them on archive, deletion and update would be a second
  lifetime to get right.
- **Keep the sweep in a thread, slowly.** It would hide a missing wake instead of excluding it.
- **A lock per Agent and the shared thread pool.** Lanes that wait for `commit_gate` would each hold a
  thread of the pool that also serves pages and files.
- **Read without `commit_gate`.** A read takes the hosting row and the Agent's records as one state,
  and some callers rely on no write between the two. That is not proven unnecessary for each caller,
  so reads keep the lock and wait for it in a thread.

- **The lane finds a stop in the committed message.** A lane that hands an input to a busy provider
  waits for it, for any time, and would read the stop only after that.

## Consequences

- A lane gives up control while a thread works, so it checks again afterwards whether the session
  still takes the input. An input that no longer fits goes back to the queue.
- A stop is written before the user's cancel is answered. When the write fails, the answer is an error
  and the turn is stopped all the same.
- A turn reads as running, and as ended, some tens of milliseconds before its input reads as taken and
  its final rows are stored. A stop in between loses nothing: the start of a turn already names its
  inputs, and the stop waits for the writes before it. Readers must wait for the row they need.
- Slow opens still delay the Agents that wait for the lock; they no longer delay the others' answers.
- Starting a CLI process still runs on the loop.
- Only the running Host may add inputs to an `agent.db`. Another process that does must stop the Host
  first or restart it afterwards: nothing wakes the lane for such a row.
- Hosting does not change while the Host runs, so a lane no longer looks for that. Whoever moves an
  Agent to another machine must close its session explicitly.
