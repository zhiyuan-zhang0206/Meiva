# meiva-guide.schedules — Declarative Scheduled Work

The [skill](SKILL.md) translates timing requirements into agent wake messages
using `meiva.schedules` and `meiva schedules`. The host that runs the agent
owns firing and delivery; each woken turn does one bounded round and returns.

Choose `at` for one instant, `cron` for a wall-clock cadence, and `every` for
periodic condition checks. A schedule belongs to the agent that creates it and
wakes that agent unless another target is named.

The SDK and CLI own their signatures. The skill owns trigger selection,
resumable round design, evidence and stopping conditions. The host side is
described in the repository's
`services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md`.
