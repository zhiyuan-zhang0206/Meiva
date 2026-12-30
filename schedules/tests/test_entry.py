# meiva:note
# The schedule entry against a real git checkout.
#
# The entry binds the commit its process loaded.

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

import meiva
from base.tests.agent_ids import agent_uuid
from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.api_contracts.host.capabilities.host_capability_wire.messages import (
    HostSDKRefusal,
    HostSDKRequest,
    HostSDKResult,
)
from base.daemon.tests.host_sdk_stub import host_sdk_stub
from base.host.env.tests.configuration import data_plane_environment
from base.native_process.loaded_commit import LoadedCommit
from schedules.jobs.entry import fresh_schedule_entry
from schedules.plans.schedule_identity import parse_scheduled_for


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo_with_commits(repo: Path, count: int) -> LoadedCommit:
    _git(repo, "init", "--initial-branch=main")
    for number in range(count):
        _git(repo, "commit", "--allow-empty", "-m", f"commit {number}")
    return LoadedCommit.capture(repo)


def test_a_fresh_entry_binds_its_machine(tmp_path: Path) -> None:
    image = _repo_with_commits(tmp_path, 1)

    with fresh_schedule_entry(
        image=image, home=tmp_path / "home", environment=data_plane_environment()
    ) as inputs:
        assert meiva.context.require_host_identity() is inputs.host_identity


def _unreached(request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
    raise AssertionError(f"a refused call reached the schedule socket: {request!r}")


def test_a_schedule_process_refuses_agent_and_schedule_reads_before_dialing(
    tmp_path: Path,
) -> None:
    image = _repo_with_commits(tmp_path, 1)
    with host_sdk_stub(_unreached) as host:
        environment = {
            **data_plane_environment(),
            "MEIVA_HOME": str(tmp_path / "home"),
            "MEIVA_SCHEDULE_ID": "41",
            **host.schedule_environ,
        }
        with fresh_schedule_entry(image=image, home=tmp_path / "home", environment=environment):
            assert meiva.context.identity == AgentIdentity(
                agent_id=None, owns_loop=False, actor="schedule:41"
            )
            for operation, call in (
                ("meiva.agents.list_agents", lambda: meiva.agents.list_agents(limit=1)),
                ("meiva.schedules", meiva.schedules.list),
                ("meiva.schedules", lambda: meiva.schedules.get(7)),
            ):
                with pytest.raises(
                    RuntimeError,
                    match=rf"^{operation} is not available to host schedule processes$",
                ):
                    call()
        assert host.requests == []


def test_a_declarative_payload_entry_binds_schedule_provenance(tmp_path: Path) -> None:
    image = _repo_with_commits(tmp_path, 1)
    environment = {
        **data_plane_environment(),
        "MEIVA_SCHEDULE_ID": "41",
        "MEIVA_AGENT_ID": str(agent_uuid(17)),
    }

    with fresh_schedule_entry(
        image=image,
        home=tmp_path / "home",
        environment=environment,
    ):
        identity = meiva.context.identity
        assert identity is not None
        assert identity.agent_id == agent_uuid(17)
        assert identity.actor == "schedule:41"
        assert identity.owns_loop is False


def test_a_machine_schedule_binds_schedule_provenance_without_owning_the_loop(
    tmp_path: Path,
) -> None:
    image = _repo_with_commits(tmp_path, 1)
    environment = {**data_plane_environment(), "MEIVA_SCHEDULE_ID": "41"}

    with fresh_schedule_entry(
        image=image,
        home=tmp_path / "home",
        environment=environment,
    ):
        assert meiva.context.identity == AgentIdentity(
            agent_id=None, owns_loop=False, actor="schedule:41"
        )
        assert meiva.self.AGENT_ID is None
        with pytest.raises(AttributeError, match="needs an established local agent workspace"):
            _ = meiva.self.WORKSPACE
        assert meiva.files.workspace_base() == Path.home()
        with pytest.raises(AttributeError, match="needs an established agent identity"):
            _ = meiva.memory.PERSONAL_PATH


def test_an_agent_only_launch_binds_the_shared_script_identity(tmp_path: Path) -> None:
    image = _repo_with_commits(tmp_path, 1)
    environment = {**data_plane_environment(), "MEIVA_AGENT_ID": str(agent_uuid(17))}

    with fresh_schedule_entry(
        image=image,
        home=tmp_path / "home",
        environment=environment,
    ):
        assert meiva.context.identity == AgentIdentity(
            agent_id=agent_uuid(17), owns_loop=False, actor=None
        )
        workspace = tmp_path / "home" / "workspaces" / str(agent_uuid(17))
        assert workspace == meiva.self.WORKSPACE
        assert workspace / "memory" == meiva.memory.PERSONAL_PATH


@pytest.mark.parametrize(
    ("environment", "message"),
    [
        ({"MEIVA_SCHEDULE_ID": "0"}, "schedule_id must be positive"),
        ({"MEIVA_SCHEDULE_ID": "soon"}, "MEIVA_SCHEDULE_ID must be an integer"),
        ({"MEIVA_AGENT_ID": "seven"}, "MEIVA_AGENT_ID must be the Agent's UUID"),
    ],
)
def test_a_fresh_entry_rejects_a_malformed_identity_environment(
    tmp_path: Path, environment: dict[str, str], message: str
) -> None:
    image = _repo_with_commits(tmp_path, 1)
    with (
        pytest.raises(ValueError, match=message),
        fresh_schedule_entry(
            image=image,
            home=tmp_path / "home",
            environment={**data_plane_environment(), **environment},
        ),
    ):
        pytest.fail("the malformed identity environment was accepted")


def test_schedule_preserves_loop_error(tmp_path: Path) -> None:
    image = _repo_with_commits(tmp_path, 1)
    primary = RuntimeError("original schedule loop error")
    prior = getattr(meiva, "context", None)

    with (
        pytest.raises(RuntimeError) as caught,
        fresh_schedule_entry(
            image=image, home=tmp_path / "home", environment=data_plane_environment()
        ) as inputs,
    ):
        assert meiva.context.require_host_identity() is inputs.host_identity
        raise primary

    assert caught.value is primary
    assert getattr(meiva, "context", None) is prior


def test_scheduled_slot_requires_an_aware_iso_datetime() -> None:
    assert parse_scheduled_for("2026-11-17T08:30:00+08:00") == datetime(
        2026, 11, 17, 0, 30, tzinfo=UTC
    )
    with pytest.raises(ValueError, match="is not set"):
        parse_scheduled_for(None)
    with pytest.raises(ValueError, match="carry a timezone"):
        parse_scheduled_for("2026-11-17T08:30:00")
