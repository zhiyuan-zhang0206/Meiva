# meiva:note
# The machine this CLI invocation acts for: the `node` its host's `host.json` names.
#
# The Agent Host bootstrap is the one record of what the host is called. It holds no capability
# flags, machine address or description, so every host that has a `host.json` is an agent runner
# reachable on `localhost`, with no description; the gateway is retired and an observability
# station is marked by the `lgtm-host` file, not by a flag. A missing or unusable `node` is an
# error, never a substitute name.
#
# The file is read at the first ask, so a verb that never asks the machine reads nothing.
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from base.cluster.machine import MachineNameMissing
from base.cluster.machine.configured import MachineFields

__all__ = ["HostNodeFields", "HostNodeSource", "host_config_in", "host_home"]

_JSON_OBJECT = TypeAdapter(dict[str, object])


# meiva:note
# The Agent Host home: `MEIVA_NODE_HOME` when set, else `~/.meiva/host`, else the legacy
# `~/.meiva-node` while only that exists.
def host_home(environ: Mapping[str, str], *, user_home: Path) -> Path:
    configured = environ.get("MEIVA_NODE_HOME")
    if configured:
        return Path(configured).expanduser()
    if (user_home / ".meiva/host").is_dir() or not (user_home / ".meiva-node").is_dir():
        return user_home / ".meiva/host"
    return user_home / ".meiva-node"


# meiva:note
# `host.json` of a host home, or the legacy `node.json` while only that exists.
def host_config_in(home: Path) -> Path:
    canonical = home / "host.json"
    legacy = home / "node.json"
    return canonical if canonical.exists() or not legacy.exists() else legacy


# meiva:note
# The `MachineFields` a host's `host.json` can answer: its node name and the facts that follow
# from being an agent host.
@dataclass(frozen=True)
class HostNodeFields:
    machine_name: str
    machine_serve_gateway: bool | None = False
    machine_serve_agent_runner: bool | None = True
    machine_serve_observability_station: bool | None = False
    machine_host: str = ""
    machine_description: str = ""


# meiva:note
# Reads `HostNodeFields` from the invocation's host home at the first call and keeps them.
class HostNodeSource:
    def __init__(self, environ: Mapping[str, str], *, user_home: Path) -> None:
        self._environ = environ
        self._user_home = user_home
        self._fields: HostNodeFields | None = None

    def __call__(self) -> MachineFields:
        if self._fields is None:
            self._fields = HostNodeFields(machine_name=self._node())
        return self._fields

    def _node(self) -> str:
        path = host_config_in(host_home(self._environ, user_home=self._user_home))
        try:
            raw = _JSON_OBJECT.validate_json(path.read_bytes())
        except OSError as exc:
            raise MachineNameMissing(
                f"cannot read {path} ({exc.strerror}): the machine name is its `node`"
            ) from exc
        except ValidationError as exc:
            raise MachineNameMissing(f"{path} is not a JSON object: {exc}") from exc
        node = raw.get("node")
        if not isinstance(node, str) or not node.strip():
            raise MachineNameMissing(f"{path} has no `node`: it names this machine")
        return node
