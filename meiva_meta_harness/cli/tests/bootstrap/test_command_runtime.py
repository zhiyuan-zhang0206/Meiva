import json
from pathlib import Path

import pytest

from base.api_contracts.machine_identity import MachineNameMissing
from base.cluster.configured_machine import ConfiguredMachineIdentity
from meiva_meta_harness.cli.database.host_node import HostNodeSource
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.cli.database.tests.command_inputs import command_machine as command_machine
from meiva_meta_harness.cli.database.tests.command_inputs import command_runtime as command_runtime


def test_the_machine_is_the_node_the_hosts_host_json_names(tmp_path: Path) -> None:
    user_home = tmp_path / "user"
    host_dir = user_home / ".meiva/host"
    host_dir.mkdir(parents=True)
    (host_dir / "host.json").write_text(json.dumps({"node": "desk", "port": 18281}))
    source = HostNodeSource({}, user_home=user_home)
    host_identity = ConfiguredMachineIdentity(source)

    assert host_identity.name() == "desk"
    assert host_identity.host() == "localhost"
    assert host_identity.description() is None


def test_the_node_home_environment_names_another_host_home(tmp_path: Path) -> None:
    other = tmp_path / "other-home"
    other.mkdir()
    (other / "host.json").write_text(json.dumps({"node": "elsewhere"}))
    environ = {"MEIVA_NODE_HOME": str(other)}

    host_identity = ConfiguredMachineIdentity(HostNodeSource(environ, user_home=tmp_path / "user"))

    assert host_identity.name() == "elsewhere"


@pytest.mark.parametrize(
    "document",
    [
        None,
        '{"node": 3}',
    ],
)
def test_a_host_json_without_a_usable_node_names_no_machine(
    tmp_path: Path, document: str | None
) -> None:
    user_home = tmp_path / "user"
    host_dir = user_home / ".meiva/host"
    host_dir.mkdir(parents=True)
    if document is not None:
        (host_dir / "host.json").write_text(document)

    host_identity = ConfiguredMachineIdentity(HostNodeSource({}, user_home=user_home))

    with pytest.raises(MachineNameMissing, match=r"host\.json"):
        host_identity.name()


# meiva:note
# The runtime holds the home the entry resolved and only that: it neither resolves a spelling nor
# creates the private directory (`meiva_meta_harness.cli.main` does both once), so building a runtime makes nothing.
def test_the_runtime_holds_the_home_it_is_handed_and_creates_nothing(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "home"

    runtime = CommandRuntime.create(home)

    assert runtime.home == home
    assert not home.exists()
