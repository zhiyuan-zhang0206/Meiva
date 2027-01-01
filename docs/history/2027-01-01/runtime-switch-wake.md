# Let the runtime switch message decide when work resumes

A runtime change and a request to continue work are separate user intents. The
presence of a message expresses the second intent across both entry points.
Basing it on whether the Agent is idle would make the same command behave
differently depending on when the Host receives it. The latest queued request
supplies its own message so a quiet configure can supersede a requested wake.

The target harness determines how much context to carry. A model or effort
change can reopen its native session and use a short notice. A different harness
needs the cross-harness snapshot even when the caller wants it to wait for input.

An applied setting and a delivered handoff are separate milestones. If another
request updates settings on the target harness before its first turn, the
unconsumed introduction still belongs to that turn. Check the original inbox
entry for settlement before deciding which notice the latest request carries. A
handoff carried alongside ordinary input is a member of that delivery batch,
so the same turn settles both receipts.
