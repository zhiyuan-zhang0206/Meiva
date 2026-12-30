# Who an app-server notification belongs to

The app server runs work this session did not start — a queued message, a review,
a compaction, and, across `thread/resume`, the tail of a turn an earlier session
ran. The response to `turn/start` names the authoritative turn. An early
`turn/started` can supply an interrupt target. Early activity waits for the
response and is then dispatched. Only activity
naming the authoritative turn contributes to the running foreground. Each
connection serves one thread.

While `thread/start` or `thread/resume` opens a thread, the session buffers
thread-scoped notifications. Once the response names the parent, it replays
them in arrival order through the child lifecycle reducer and parent filter.
This also covers frames read from the same stdout write as the response.
Startup fails explicitly if the opening buffer exceeds `max_buffered_events`.

During launch, notifications without a turn ID or the matching thread ID
cannot be attributed. The early buffer applies `max_buffered_events` to assistant text
deltas while retaining control notifications. A rejected launch
discards the buffer.

| Notification | Effect |
|---|---|
| `turn/started` while an input turn is starting | Provides a provisional interrupt target. |
| `turn/start` response | Binds the authoritative provider turn ID. |
| `turn/started` without an input turn in progress | Opens an observed `HARNESS` turn when the ID is new. |
| `turn/completed` naming a known turn | Emits `TurnCompleted` for the bound or observed turn and settles that turn's inputs. |
| Non-retrying `error` attributed to a turn | Emits `TurnFaulted`, except for a usage-limit error. |
| A terminal notification whose turn is unknown | Leaves the live turn and its event stream untouched. |

A pending compaction consumes its own completion and error notifications. A
transport close reports `SessionFailed` for the session. See
[shared attribution](../../docs/attribution.md) and the adapter tests in
`tests/test_attribution.py`.
