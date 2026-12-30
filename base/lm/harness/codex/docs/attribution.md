# Who an app-server notification belongs to

The app server runs work this session did not start — a queued message, a review,
a compaction, and, across `thread/resume`, the tail of a turn an earlier session
ran. Each connection serves one thread. Notifications for a bound turn go directly
to that turn, including autonomous turns that overlap a submitted input. A new input
can bind to its `turn/start` response or to a completed parent `userMessage` item naming
its exact client key. An early `turn/started` alone supplies an interrupt target.

While `thread/start` or `thread/resume` opens a thread, the session buffers
thread-scoped notifications. Once the response names the parent, it replays
them in arrival order through the child lifecycle reducer and parent filter.
This also covers frames read from the same stdout write as the response.
Startup fails explicitly if the opening buffer exceeds `max_buffered_events`.

During launch, unbound frames that name the parent thread and a candidate turn
wait for pickup evidence. Once a candidate binds, its buffered activity is emitted in
arrival order. The early buffer applies `max_buffered_events` to assistant text deltas while
retaining control notifications. A rejected launch discards unbound frames.

| Notification | Effect |
|---|---|
| `turn/started` while an input turn is starting | Provides a provisional interrupt target. |
| `turn/start` response or matching opening user item | Binds the provider turn ID and publishes the input turn. |
| `turn/started` outside an unbound launch | Opens an observed `HARNESS` turn when the ID is new. |
| `turn/completed` naming a known turn | Emits `TurnCompleted` for the bound or observed turn and settles that turn's inputs. |
| Non-retrying `error` attributed to a turn | Emits `TurnFaulted`, except for a usage-limit error. |
| A terminal notification whose turn is unknown | Leaves the live turn and its event stream untouched. |

A pending compaction consumes its own completion and error notifications. A
transport close reports `SessionFailed` for the session. See
[shared attribution](../../docs/attribution.md) and the adapter tests in
`tests/test_attribution.py`.
