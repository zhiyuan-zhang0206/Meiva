# meiva:note
# The machine this CLI invocation acts for: the `node` its host's `host.json` names.
#
# The Agent Host bootstrap is the one record of what the host is called. It holds no
# machine address or description, so the machine is reachable on `localhost`, with no description.
# A missing or unusable `node` is an error, never a substitute name.
#
# The file is read at the first ask, so a verb that never asks the machine reads nothing.
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from base.api_contracts.machine_identity import MachineNameMissing
from base.cluster.configured_machine import MachineFields
from base.paths.host_home import host_home
from meiva_meta_harness.host.host_bootstrap import host_config_path

__all__ = ["HostNodeFields", "HostNodeSource"]

_JSON_OBJECT = TypeAdapter(dict[str, object])


# meiva:note
# The `MachineFields` a host's `host.json` can answer: its node name, with the defaults for the
# facts that file does not hold.
@dataclass(frozen=True)
class HostNodeFields:
    machine_name: str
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
        path = host_config_path(host_home(self._environ, user_home=self._user_home))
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
