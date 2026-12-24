# Fleet Skills — feature-carried skills

## What It Is

The `meiva_fleet` feature, besides registering SDK surfaces (notify / tasks / self), **carries skills**: each child of `meiva_builtins/features/fleet/skills/` loads at the top level under its own name, from the copy the Host puts in `~/.meiva/skills/` (`meiva.skills.meiva_fleet`, `meiva.skills.reduce_context_switch_for_human`).

- [meiva_fleet](../../skills/meiva-fleet/README.md) — fleet collaboration master outline: orchestrator decomposition / worker delegation / aggregation judgment + task↔fleet interaction rules + communication dichotomy
- [reduce-context-switch-for-human](../../skills/reduce-context-switch-for-human/README.md) — interrupt discipline: default queuing via `meiva.ui.ask`, batch by manager subtree, progress rolls up, push only for truly urgent matters

## Notes

- `meiva-fleet` is indexed in every agent's prompt, like every other loaded skill (`skills_to_inject_into_system_prompt` defaults to `*`) — fleet collaboration conventions are one `meiva.help` away from any agent; bodies are always pulled on demand.
- For the skill mechanism and origin axis (origin=built-in feature), see [Skill System](../../../../../meiva/skills/README.md); for the feature overview, see [Meiva Fleet](../meiva_fleet.md).
