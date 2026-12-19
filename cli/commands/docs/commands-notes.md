# Command package notes

## Notes

- `agents/node_client.py` holds `meiva agents ls`, `timeline` and `send` (Node gateway
  routes) and `configure` and `reconcile` (local Agent Host routes).
- `agents/node_questions.py` holds `meiva agents questions` and `meiva agents answer`.

- The host's macOS Application Firewall allowlist is read and synced by `meiva firewall status`
  and `meiva firewall sync` (`firewall/firewall_command.py`).
- Rendered copies and their drift policy: [Rendered files](../host_render/docs/rendered-files.md).
- Explicit editable-install inspection and write-window primitives are described
  in [Editable Install Guard](editable-install-guard.md).
