# Configuration and Bootstrap

`base/config` is retired; each fact has one owner
([decision](../../../docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md)).

- **Node bootstrap**: `host.json`, read once by `NodeConfig` (strict and closed). Launch commands
  render node identity and per-process launch facts as explicit arguments or a closed request
  file. `HostConfig` composes that bootstrap with the seeded Agent registry in `state/host.db`;
  `host.json` never carries `agents`, `routes`, `agent_numbering` or `legacy_aliases`.
- **Agents and their settings**: `state/host.db` and `state/agents/<uuid>/agent.db`. A fresh node
  seeds the host.db registry with `host_runtime.registry.seed` or the offline `host_runtime.birth`
  command. An agent's per-agent pins are validated at the spawn/restart boundary and resolved into
  `base/host/env/agent_slices.AgentSlices`.
- **Defaults**: constants in the owning module. The agent-runtime defaults live in
  `base/host/env/agent_slices.py`; model tuning defaults in `base/lm/registry.py` (`DEFAULT_TUNING`);
  machine identity comes from the host's `host.json`; health ports from
  `base/host/env/port_table.py`; helper defaults from `base/sessions/helperproc.py`.
- **Credentials**: delivered by the host (0600 credential files named by the host configuration, or
  a child's launch environment); no process reads a `.env`.
- **Environment**: `base/host/env/registry.py` owns the remaining env-key inventory and child-env
  projections.

`MEIVA_HOME` is a path, not configuration: it is read by
`base.paths.home.resolve_meiva_home` and a git-hook-launched script that reaches application code
calls `boot_actions.enter_scratch_home()` first (behind `if __name__ == "__main__":`, never at
import; it refuses inside pytest).
