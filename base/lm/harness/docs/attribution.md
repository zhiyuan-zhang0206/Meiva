# Who a provider message belongs to

A provider sends more than the answers to what it was asked: it reports a
background command that finished after its turn ended, and — in the Claude CLI's
case — runs a turn of its own over that report. Every message therefore has to be
attributed before it becomes an event, and three events say what happened, each
carrying exactly what it knows.

| Event | Means | What a reader may do with it |
|---|---|---|
| `TurnFaulted(turn_id, error)` | this turn failed | end the turn it names; a turn id it does not name is not ours to fail |
| `SessionFailed(error)` | the session failed | end the turn that was waiting on it as a closed session, and rebuild; it never names a turn |
| `UnsolicitedOutput(source, text)` | the provider produced this on its own | deliver it as inbound content; never a turn boundary, never a failure |

ARP failures retain their declared scope throughout the event stream. Readers
attribute `TurnFaulted` by its turn ID and handle `SessionFailed` at the
session boundary.

## Three rules, none of them an adapter's job

- **`_claim(origin_id)`** is the one entry point: a message that names no turn is
  the running turn's, and a message that names one is the running turn's only
  when that turn carries the same name (`ActiveTurn.provider_turn_id`, which an
  adapter sets once it learns its provider's name for a turn). An adapter passes
  its provider's own name and nothing else — it does not decide.
- **`_unsolicited(event)`** records the event and hands it to the session's sink,
  which the binding carries (`SessionBinding.unsolicited`).
- **Every turn starts from a clean queue.** `_start_input_turn` discards whatever nobody
  consumed while the session was idle — the stream's end marker excepted — so an
  event that belonged to no turn cannot be read as the next turn's outcome. Without
  this, an idle session's failure reads as the next turn's outcome.

## Holding dispatch

`_hold_dispatch(seconds)` keeps the session from reading itself idle while the provider
runs a turn of its own, so a turn of ours is not started in the middle of it
(`_idle()` is false); `_release_dispatch()` ends it. The bound is the adapter's own, because
only the adapter knows how long its provider may take.
