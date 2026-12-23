# Built-in features

Four graph contributions ship as static modules of the kernel repository. They are wired by name in
`registry.py` (graph contributions) and `code/surface.py` (project context and project skill roots for the exec child);
nothing discovers, enables or disables them, and they are not extensions: the only extension
mechanisms are MCP servers and skills ([Extensions](../../docs/extensions/extensions.md)).
Feature ids are the state-channel and telemetry names (`<id>__<field>`) and stay stable.
The contribution types, hook contract and activation telemetry are in
[Feature Contributions](docs/contributions.md); each feature below owns its own behavior docs.

| Feature | Responsibility |
|---|---|
| [meiva_code — Coding Convention](code/docs/meiva_code.md) | Coding workspace and context |
| [meiva_fleet — Fleet Overview](fleet/docs/meiva_fleet.md) | Agent collaboration and tasks |
| [meiva_memory — Memory Pool](memory/docs/meiva_memory.md) | Long-term memory |
| [meiva_self_evolution — Self-Evolution](self_evolution/README.md) | Self-evolution hooks and compact reminder |

[To-user panel](to_user/docs/meiva_to_user.md) is documented with the workspace document contract.

Skills a feature carries live under its own `skills/` directory.
