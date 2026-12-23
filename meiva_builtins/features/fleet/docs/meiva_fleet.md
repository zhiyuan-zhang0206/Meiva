# Fleet collaboration

The Fleet feature contributes collaboration guidance to Meiva Harness agent prompts; external
CLIs receive Meiva guidance through the built-in skills synced into their homes. Core `meiva.agents` owns the agent directory, messaging and lifecycle.
Core `meiva.ui.ask` delivers questions and keeps them open until the user answers or closes them.

## Coordination

- Use `meiva.agents.send_message` to assign work, report progress or hand off artifacts.
- Send the result to your delegator with `meiva.agents.send_message` and end the turn.
- Use schedules for recurring checks and time-based follow-up. Track repository bugs and CI
  failures in GitHub Issues. Record durable context in the workspace's `memory/MEMORY.md`.

See [agent messaging](neighbors/agent_messaging.md), [agent lifecycle](spawn.md),
[questions](questions.md), and the [Fleet skill](../skills/meiva-fleet/SKILL.md).

The core conversation prompt owns the guidance for reaching the user.
