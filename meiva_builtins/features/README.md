# Built-in features

Five capabilities ship as static modules of the kernel repository. They are wired by name in
`registry.py` (graph contributions) and `exec_surface.py` (what an exec child adds to the SDK);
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
| [meiva_to_user — To-User Panel Soft-Limit Reminder](to_user/docs/meiva_to_user.md) | To-user panel soft-limit reminder |

Skills a feature carries live under its own `skills/` directory. Usage and balance collectors
(`meiva_builtins/plugins/meiva_usage/`, kept only for `host_snapshot.py`) are not a feature;
see its [README](../plugins/meiva_usage/README.md).
