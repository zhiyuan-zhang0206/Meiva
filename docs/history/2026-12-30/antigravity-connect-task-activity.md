# Antigravity Connect task activity

Agy 1.6.5's isolated same-peer probes established three separate events. The
second prompt was accepted in about 8–12 ms, a wake or callback tool could finish
before the new input ran, and the provider could combine or omit the background
reply text. We removed the write gate and kept transcript-based attribution for
the text the provider produced.

The same probes canceled an old detached shell command together with a new
foreground command, even after the old turn's final planner. The settled
Connect step reported `CANCELED` and exit code `-1` while the old launch in the
transcript still reported `RUNNING`. Shared Connect observations now drive live
work for ACP and Bridge. The transcript remains the source for durable history.

We dropped local timer, command and descendant expiry. In ACP an unreadable
activity snapshot keeps the peer resident, and the next observation can settle
it. We kept the timer-only foreground detach because the provider can keep an
armed timer's prompt open after the foreground reply completes.

CI exposed a second boundary. The Host used the work list both for idle eviction
and for naming lost tasks at shutdown. Unverified activity now retains the
resident through a separate flag, while the task list carries confirmed items.
