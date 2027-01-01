# Show when a running turn takes a message

A running Antigravity turn processed two follow-ups in send order, but the Dock
listed both as pending until the record of the turn closed. Separating the
managed preview from the durable timeline had removed the browser's early
signal while keeping the lane's input attribution.

Use the open turn's existing membership for the live view. A message can leave
the queue as soon as its turn takes it, and a fresh page sees the same state as
the stream. Writing a completed timeline row on pickup would advance durable
history before record projection establishes the result and placement.
