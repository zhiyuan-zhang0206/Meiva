# meiva-guide.schedules — Declarative Scheduled Work

The [skill](SKILL.md) translates timing requirements into scripts and agent wake messages
using `meiva.schedules` and `meiva schedules`. The host that runs the agent
owns firing, delivery and script runs; each script run or woken turn does one bounded round.
A script wakes an agent only when it sends a message.

Choose `at` for one instant, `cron` for a wall-clock cadence, and `every` for
periodic condition checks. A schedule belongs to the agent that creates it and
wakes that agent unless another target is named.

The SDK and CLI own their signatures. The skill owns trigger selection,
resumable round design, evidence and stopping conditions. The host side is
described in the repository's
`meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md`.
