# Claude Code timeline drain recovery

In [#9630](https://github.com/zhiyuan-zhang0206/Meiva/issues/9630), the
projection drain timed out and the runner kept the Claude CLI alive. That
process continued appending to its transcript while the durable timeline
stopped advancing.

We chose to retire the process on an unfinished drain timeout. Keeping it
resident would require replaying the opening of its current turn across
projection lifetimes. A fresh process establishes its next turn opening
through the ordinary subscription path. This can end work still running
inside the retired CLI. Complete rows already on disk remain eligible for
the existing record recovery, which reads from the committed source cut.
