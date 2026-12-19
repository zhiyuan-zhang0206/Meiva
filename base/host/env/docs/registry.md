# Environment declaration registry

`base/host/env/registry.py` owns the environment-key inventory and its child/session
projections. The retired configuration plane no longer declares `Settings` aliases: the
host-scoped keys, the daemon passthrough keys (display/home/account variables, network proxy
settings, temporary directories, the TLS bundle) and the health-port/derive surfaces are named
explicitly in `registry.py` and `agent_env.py`. PATH and VIRTUAL_ENV are registered inventory keys
rebuilt at the delivery site rather than copied blindly. Provider declarations declare removable
provider keys; those declarations load at the delivery boundaries that consume them.

## Consumers

- **Forwarding** (`child_env(environ)`) — the parent-to-child env view of a daemon or session child. Native launchers receive an environment dict; secrets never ride argv. `session_child_env_keys()` names the same view as a key set for a consumer that must *close* an inherited environment rather than build one — the Claude adapter blanks every other key because its SDK merges the parent environment under the mapping it is given.
- **Temp root** (`temp_dir_of(environ)`) — the directory the temp keys of a given dict name, in the order a POSIX tool reads them. A caller holding the child dict names the directory its child will use, where `tempfile.gettempdir()` would answer for the parent process instead.

## Hand-maintained classifications

- `_HEALTH_PORT_SERVICES` selects services whose health-port aliases feed the health/derived environment views.
- `_DERIVED_ENV_KEYS` names the `derive_env()` output surface.
- `HOST_SCOPE_ENV_KEYS` names the host-scoped keys a daemon/session child may inherit; cluster- and
  agent-scoped values never ride that view.

Passthrough keys that duplicate a session-forward key are rejected. A new host-scoped key or
health-port service needs a line in `registry.py`/`agent_env.py` and its owner.

## Related owners

- [Host configuration topology](../../../../docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md) — launch specs, `host.json` bootstrap and agent settings.
- [Host primitives](../../docs/host.md) — host primitives.
