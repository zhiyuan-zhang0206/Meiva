import json
import sys
from pathlib import Path

import pytest

from base.cluster.machine import MachineIdentityReader, MachineNameMissing
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.host.proc import run_bounded
from base.paths import repo_root
from base.sessions.helperproc import helper_for
from cli.database.host_node import HostNodeSource
from cli.database.runtime import CommandRuntime
from cli.database.tests.command_inputs import command_machine as command_machine
from cli.database.tests.command_inputs import command_runtime as command_runtime


# meiva:note
# The child's home carries an invalid configuration value, so it cannot prepare configuration: construction must still be lazy.
def test_root_construction_reads_no_configuration(tmp_path: Path) -> None:
    user_home = tmp_path / "user"
    user_home.mkdir()
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    env_file = home / ".env"
    env_file.write_text(
        "MEIVA_MACHINE_SERVE_GATEWAY=true\nMEIVA_MACHINE_SERVE_AGENT_RUNNER=notabool\n"
    )
    before = env_file.read_bytes()

    child = run_bounded(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "cli.tests.guards.command_runtime_child",
            str(home),
        ],
        cwd=user_home,
        env={
            "HOME": str(user_home),
            "MEIVA_HOME": str(home),
            "PATH": "/usr/bin:/bin",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert child.returncode == 0, child.stderr
    assert env_file.read_bytes() == before
    assert sorted(path.name for path in home.iterdir()) == [".env"]


def test_the_machine_is_the_node_the_hosts_host_json_names(tmp_path: Path) -> None:
    user_home = tmp_path / "user"
    host_dir = user_home / ".meiva/host"
    host_dir.mkdir(parents=True)
    (host_dir / "host.json").write_text(json.dumps({"node": "desk", "port": 18281}))
    source = HostNodeSource({}, user_home=user_home)
    machine = ConfiguredMachineIdentity(source)

    assert machine.name() == "desk"
    assert machine.role() == frozenset({"agent-runner"})
    assert machine.host() == "localhost"
    assert machine.description() is None


def test_the_node_home_environment_names_another_host_home(tmp_path: Path) -> None:
    other = tmp_path / "other-home"
    other.mkdir()
    (other / "host.json").write_text(json.dumps({"node": "elsewhere"}))
    environ = {"MEIVA_NODE_HOME": str(other)}

    machine = ConfiguredMachineIdentity(HostNodeSource(environ, user_home=tmp_path / "user"))

    assert machine.name() == "elsewhere"


@pytest.mark.parametrize(
    "document", [None, "{", "[]", "{}", '{"node": ""}', '{"node": 3}'], ids=str
)
def test_a_host_json_without_a_usable_node_names_no_machine(
    tmp_path: Path, document: str | None
) -> None:
    user_home = tmp_path / "user"
    host_dir = user_home / ".meiva/host"
    host_dir.mkdir(parents=True)
    if document is not None:
        (host_dir / "host.json").write_text(document)

    machine = ConfiguredMachineIdentity(HostNodeSource({}, user_home=user_home))

    with pytest.raises(MachineNameMissing, match=r"host\.json"):
        machine.name()


def test_narrow_machine_fixture_borrows_the_invocation_owner(
    command_runtime: CommandRuntime, command_machine: MachineIdentityReader
) -> None:
    assert command_machine is command_runtime.machine


def test_the_runtime_runs_with_the_helper_its_hosts_platform_has(tmp_path: Path) -> None:
    runtime = CommandRuntime.create(tmp_path)
    helper = runtime.helper
    assert (helper is None) == (
        helper_for(runtime.host.platform, home=tmp_path, port=lambda: 1) is None
    )
    assert (helper is None) == (runtime.host.platform.system == "linux")
    if helper is not None:
        assert callable(helper)


# meiva:note
# The runtime holds the home the entry resolved and only that: it neither resolves a spelling nor
# creates the private directory (`cli.main` does both once), so building a runtime makes nothing.
def test_the_runtime_holds_the_home_it_is_handed_and_creates_nothing(tmp_path: Path) -> None:
    home = tmp_path.resolve() / "home"

    runtime = CommandRuntime.create(home)

    assert runtime.home == home
    assert not home.exists()


def test_the_runtime_holds_the_session_the_checkout_and_the_terminal_of_the_process(
    tmp_path: Path,
) -> None:
    runtime = CommandRuntime.create(tmp_path)

    assert runtime.session.user_home == Path.home()
    assert runtime.checkout == repo_root()
    assert runtime.terminal.stdout is sys.stdout


def test_creating_a_runtime_boots_no_environment(tmp_path: Path) -> None:
    runtime = CommandRuntime.create(tmp_path)
    assert runtime.environment.values is None
    runtime.environment.values = {"MEIVA_MACHINE_NAME": "desk"}
    assert runtime.host_after_config().environ == {"MEIVA_MACHINE_NAME": "desk"}
