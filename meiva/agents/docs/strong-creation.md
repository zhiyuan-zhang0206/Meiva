# Keyed Agent Creation

`meiva.agents.spawn` sends one `SpawnAgent` request over the host SDK socket of
the process that runs the caller. The host creates a fresh Agent from the
caller's approved child profile; a fork and any overlay key other than
`llm_model`, `reasoning_effort` and `harness` are refused before the request
is sent.

## Operation key

`operation_key` names one creation intent. The host's managed birth records a
receipt derived from that key, so a second request with the same key returns
the child the first one created instead of creating a twin. Keep the key and
the arguments unchanged while recovering an uncertain outcome; a different key
is a different creation. When the caller passes no key the host allocates one,
and that creation cannot be recovered by retrying.

A returned alias proves the birth was accepted, not that the child's process is
ready or has run its first prompt.

## Where it is available

Only a process the host launched as an Agent holds the agent socket. A host
schedule process holds the schedule socket alone, so `spawn` there is refused
by name ("is not available to host schedule processes"); outside a host the
call fails with "requires an active node host SDK socket".
