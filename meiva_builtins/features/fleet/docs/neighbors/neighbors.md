# Neighbors — Inter-Agent Communication and Discovery

## Responsibility

Any agent can contact another agent directly. Use the
[peer reporting contract](../../skills/meiva-fleet/SKILL.md#peer-reporting-contract)
to decide when to send and the
[interrupt discipline skill](../../skills/reduce-context-switch-for-human/SKILL.md)
for routing to the delegator or user.

## Relationship to Other Subsystems

- [Spawn](../spawn.md) — spawn and messaging establish ties
- [meiva.self](../../../../../meiva/self/README.md) — discover peers via label
- [Meiva Fleet](../meiva_fleet.md) — overview
