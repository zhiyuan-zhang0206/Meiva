# Place a turn's inputs where the harness took them

A user noticed that a peer message received during an Antigravity turn appeared above its first
thought. The input was recorded after fourteen tool calls. Separating previews from history had
left no way for the input's durable sequence to describe its position among those previews.
Settlement also kept the ordered input membership and work in separate lists.

We chose the position proved by the harness. An input is visible when the Host accepts it.
Until context entry, a user message stays in the Dock and a pending peer message stays after
the running work. Once the harness takes it, the input occupies a position among that work.
The record places the same inbox row in the same manner on completion. When the position cannot
be recovered, projection keeps the turn's existing input order. Published history is left alone.

An overlay reference gives an existing inbox row a position without changing its identity or
its durable cursor. Replay is delivered in bounded frames and its run-state boundary commits the
received rows and retires the overlays together. This preserves the cursor on a connection loss
mid-replay.

We rejected sorting on reception time. The Host can receive an input during a tool call that
the harness completes before it enters context. Timestamps also need not exist for each step.
We also rejected materializing previews again because the history, attention and quote paths
would have to account for draft rows.
