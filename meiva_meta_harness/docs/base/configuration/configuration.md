# Configuration and Bootstrap

`base/config` is retired; each fact has one owner
([decision](../../../../docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md)).

- **Node bootstrap**: `host.json`, read once by `NodeConfig` (strict and closed). Launch commands
  render node identity and per-process launch facts as explicit arguments or a closed request
  file. `HostConfig` composes that bootstrap with the seeded Agent registry in `state/host.db`;
  `host.json` never carries `agents` or `routes`.
- **Agents and their settings**: `state/host.db` and `state/agents/<uuid>/agent.db`. A fresh node
  seeds the host.db registry with `host_runtime.registry.seed`. An agent's per-agent pins are validated at the spawn/restart boundary and resolved into
  `base/host/env/agent_slices.AgentSlices`.
- **Defaults**: constants in the owning module. The agent-runtime defaults live in
  `base/host/env/agent_slices.py`; model tuning defaults in `base/api_contracts/harness/model/model_catalog.py` (`DEFAULT_TUNING`);
  machine identity comes from the host's `host.json`; health ports from
  `base/host/env/port_table.py`.
- **Credentials**. The host reads the file named by `host.json` `credentials_file` through
  [`meiva/support/credentials.py`](../../../../meiva/support/credentials.py). SDK consumers resolve credentials
  lazily under `MEIVA_NODE_HOME`.
- **Environment**. The [process table](../../../../base/host/env/processes.py) builds the closed environment
  for each kind from explicit homes, OS keys, proxy settings and launch facts.

`MEIVA_HOME` is a path, not configuration: it is read by
`base.paths.home.resolve_meiva_home` and a git-hook-launched script that reaches application code
calls `boot_actions.enter_scratch_home()` first (behind `if __name__ == "__main__":`, never at
import; it refuses inside pytest).
