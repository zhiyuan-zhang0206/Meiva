# Built-in plugins

These packages ship with Meiva. The generic registration, contribution surfaces,
loading and manifest contracts belong to [Plugin System](../../docs/plugins/plugins.md).
Each implementation below owns its behavior and component documentation.

| Plugin | Responsibility |
|---|---|
| [meiva_code — Coding Convention Plugin](meiva_code/docs/meiva_code.md) | Coding workspace and context |
| [meiva_fleet — Fleet Plugin Overview](meiva_fleet/docs/meiva_fleet.md) | Agent collaboration and tasks |
| [meiva_memory — Memory Pool Plugin](meiva_memory/docs/meiva_memory.md) | Long-term memory |
| [meiva_self_evolution — Self-Evolution Plugin](meiva_self_evolution/README.md) | Self-evolution hooks and compact reminder |
| [meiva_to_user — To-User Panel Soft-Limit Reminder](meiva_to_user/docs/meiva_to_user.md) | To-user panel soft-limit reminder |
| [meiva_usage — Usage and Balance Probes](meiva_usage/README.md) | Host-local subscription balance publisher (a module, not a plugin) |

Skills and MCP packages have separate catalogs under Built-ins; plugin-owned
skills remain under their plugin's component tree.
