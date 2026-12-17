# meiva:note
# Compose gateway access from a root's explicit configuration.
# meiva:link base/cluster/machine/docs/machine.md

from collections.abc import Mapping
from pathlib import Path

from base.cluster.machine import GatewayAccess
from base.config import ConfigBoot
from base.config.domains.gateway import GatewaySettings
from base.config.domains.storage.data_plane import DataPlaneSettings
from base.host.env.bootstrap import launch_facts
from base.host.env.dotenv_file import env_file_path, read_env_aliases

__all__ = ["gateway_access_from_boot", "gateway_access_from_environment"]


# meiva:note
# How to reach and authenticate to the gateway, from this root's configuration.
#
# Reads the configuration fields, the launch environment this owner holds and the home's
# `.env` now; a root builds it where it first dials the gateway.
def gateway_access_from_boot(config: ConfigBoot) -> GatewayAccess:
    view = config.view
    facts = config.launch_facts()
    return GatewayAccess(
        gateway_url=view.gateway.gateway_url,
        cluster_secret=view.data_plane.cluster_secret,
        remote_plane=False,
        machine_token=facts.machine_token,
        launcher_profile=facts.launcher_profile,
        gateway_home=facts.gateway_home,
    )


# meiva:note
# The same access from the environment a root booted with (`boot_process_environment`) and the
# home whose `.env` says whether this unit serves the gateway; the file is read now.
def gateway_access_from_environment(env: Mapping[str, str], *, home: Path) -> GatewayAccess:
    values = dict(env)
    facts = launch_facts(env, env_file=read_env_aliases(env_file_path(home)))
    return GatewayAccess(
        gateway_url=GatewaySettings.from_environment(values).gateway_url,
        cluster_secret=DataPlaneSettings.from_environment(values).cluster_secret,
        remote_plane=False,
        machine_token=facts.machine_token,
        launcher_profile=facts.launcher_profile,
        gateway_home=facts.gateway_home,
    )
