# Let the runtime switch message decide when work resumes

A runtime change and a request to continue work are separate user intents. The
presence of a message expresses the second intent across both entry points.
Basing it on whether the Agent is idle would make the same command behave
differently depending on when the Host receives it. The latest queued request
supplies its own message so a quiet configure can supersede a requested wake.

The target harness determines how much context to carry. A model or effort
change can reopen its native session and use a short notice. A different harness
needs the cross-harness snapshot even when the caller wants it to wait for input.
