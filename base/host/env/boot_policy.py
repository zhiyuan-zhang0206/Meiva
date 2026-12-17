# meiva:note
# The pure decisions of the config boot: which flag spelling is on, and the never-dialed data-plane
# placeholder.
#
# Values in, values out: nothing here reads the environment, a file, the clock or the network.
# `base.host.env.bootstrap` is the shell that reads them.


from __future__ import annotations

from collections.abc import Mapping

__all__ = [
    "PLACEHOLDER_DB_URL",
    "PLUGIN_CLUSTER_CONFIG_ENV",
    "serve_flag",
]

# meiva:note
# Planted as MEIVA_DB_URL when a boot has no cluster connection facts (the lite
# boot's placeholders, `base/config/_lite.py`). A syntactically valid URL that
# can never reach a real database (port 1 on loopback), so a stray connection
# fails loudly instead of silently hitting a database a host `.env` points at.
# base/db.connect() detects it and raises an actionable error.
PLACEHOLDER_DB_URL = "postgresql://no-cluster@127.0.0.1:1/run-meiva-start-first"

PLUGIN_CLUSTER_CONFIG_ENV = "MEIVA_PLUGIN_CLUSTER_CONFIG"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


# meiva:note
# Settings-free mirror of one capability flag's resolution: `env`
# `MEIVA_MACHINE_SERVE_*` > the home's `.env` values (`env_file`) > False.
#
# Normal config boot has already loaded the `.env` into the environment before
# this runs, so its value is in `env`. Settings-lite maintenance commands do
# not load it: they pass the file's values too, so `meiva config --local`
# correctly sees a gateway unit without constructing Settings.
# `base.cluster.machine` reads the flag through Settings, which does not exist
# yet while this module runs. A malformed value resolves False here; the real
# resolver raises on it loudly later, so the config-source decision can never
# silently disagree with the machine role.
def serve_flag(env_key: str, env: Mapping[str, str], env_file: Mapping[str, str]) -> bool:
    raw = env.get(env_key)
    if raw is not None and raw.strip():
        return raw.strip().lower() in _TRUTHY
    raw = env_file.get(env_key)
    if raw is not None and raw.strip():
        return raw.strip().lower() in _TRUTHY
    return False
