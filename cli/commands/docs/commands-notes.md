# Command package notes

## Notes

- Gate is an ordinary gateway service selected into the root manifest. Planned
  root downtime includes its entry port; it has no separate OS job or detached
  launcher. See [Fleet UI Gate](../../../services/entrypoints/gate/docs/gate.md).

- `agents/node_client.py` holds `meiva agents ls`, `timeline` and `send` (Node gateway
  routes) and `configure` and `reconcile` (local Agent Host routes).
- `agents/node_questions.py` holds `meiva agents questions` and `meiva agents answer`.

- The host's macOS Application Firewall allowlist is read and synced by `meiva firewall status`
  and `meiva firewall sync` (`converge/firewall_command.py`).
- Converge-managed copies and their drift policy:
  [Converge-rendered files](../converge/docs/rendered-files.md).
- Explicit editable-install inspection and write-window primitives are described
  in [Editable Install Guard](editable-install-guard.md).
