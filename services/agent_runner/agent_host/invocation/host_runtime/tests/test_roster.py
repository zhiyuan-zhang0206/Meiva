from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from base.agents.inbox.host_write import NotCurrentHostError
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    OPERATOR,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.db.sqlite.write import write_transaction
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites

_ROSTER_SIZE = 1000


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"roster must not wake {agent}")


class _RejectCommitGate:
    def __enter__(self) -> object:
        pytest.fail("roster must not enter the commit gate")

    def __exit__(self, *_exc: object) -> None:
        pass


def _agent(index: int) -> UUID:
    return UUID(f"0198c1a0-0000-7000-8000-{index:012x}")


def _seed_roster(home: Path, count: int, *, darwin: bool) -> HostLocalWrites:
    document = signed_membership()
    trust = verify_document(document)
    membership = MembershipLog(CLUSTER, public_key(KEYS["operator"]), trust.revision.digest)
    node = HostLocalNode(home, home / "node.db", membership, "mini", darwin, 0, _RejectCommitGate())
    with write_transaction(node.node_database, darwin=darwin, timeout_s=0) as conn:
        membership.create_schema(conn)
        membership.append(conn, document)
    for index in range(count + 2):
        agent = _agent(index)
        directory = home / str(agent)
        directory.mkdir()
        authority = AgentAuthorityStore(CLUSTER, agent, node.local_node)
        with write_transaction(directory / "agent.db", darwin=darwin, timeout_s=0) as conn:
            authority.create_schema(conn)
            if index == count:
                continue
            host = "air" if index == count + 1 else node.local_node
            origin = signed_link(
                index=0,
                host=host,
                kind=LinkKind.ORIGIN,
                previous=None,
                signer=OPERATOR,
                agent=agent,
            )
            if host == node.local_node:
                authority.activate(conn, trust=trust, chain=[origin])
            else:
                authority.observe(conn, trust=trust, chain=[origin])
    return HostLocalWrites(node, lambda _principal, _agent: False, _NoWake())


def test_large_roster_reads_committed_placements_while_writers_hold_sqlite_locks(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _seed_roster(home, _ROSTER_SIZE, darwin=False)
    candidates = [_agent(index) for index in range(_ROSTER_SIZE + 3)]
    with (
        write_transaction(writes.node.node_database, darwin=False, timeout_s=0),
        write_transaction(home / str(candidates[0]) / "agent.db", darwin=False, timeout_s=0),
    ):
        roster = list(writes.read_roster_placements(candidates))
    assert [placement.agent for placement in roster] == candidates[:_ROSTER_SIZE]
    assert all((placement.host_node, placement.generation) == ("mini", 0) for placement in roster)
    assert not (home / str(candidates[-1])).exists()


def test_roster_requires_local_membership(tmp_path: Path) -> None:
    writes = _seed_roster(tmp_path.resolve(), 0, darwin=False)
    with write_transaction(writes.node.node_database, darwin=False, timeout_s=0) as conn:
        _ = conn.execute("DELETE FROM membership_head")
        _ = conn.execute("DELETE FROM membership_log")
    with pytest.raises(NotCurrentHostError, match="signed node membership"):
        _ = list(writes.read_roster_placements([_agent(0)]))


def test_build_schedule_environment_injects_node_machine_name(tmp_path: Path) -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
        build_schedule_environment,
    )

    home = tmp_path / "node-home"
    env = build_schedule_environment(
        {
            "PATH": "/usr/bin",
            "LANG": "en_US.UTF-8",
            "MEIVA_MACHINE_NAME": "stale-host",
            "SECRET_TOKEN": "must-be-dropped",
        },
        home=home,
        node="codex-wuji",
    )
    assert env == {
        "PATH": "/usr/bin",
        "LANG": "en_US.UTF-8",
        "HOME": str(home),
        "MEIVA_HOME": str(home),
        "MEIVA_MACHINE_NAME": "codex-wuji",
    }


def test_resolve_system_timezone_uses_tz_or_localtime_or_fallback(tmp_path: Path) -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
        resolve_system_timezone,
    )

    now = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    assert resolve_system_timezone({"TZ": "Asia/Tokyo"}, now) == "Asia/Tokyo"

    zone_target = tmp_path / "usr" / "share" / "zoneinfo" / "America" / "Los_Angeles"
    zone_target.parent.mkdir(parents=True)
    _ = zone_target.write_text("")
    localtime_link = tmp_path / "localtime"
    localtime_link.symlink_to(zone_target)
    assert (
        resolve_system_timezone({}, now, localtime_path=str(localtime_link))
        == "America/Los_Angeles"
    )

    fallback = resolve_system_timezone({}, now, localtime_path=str(tmp_path / "missing"))
    assert isinstance(fallback, (str, tzinfo))
    if isinstance(fallback, str):
        _ = ZoneInfo(fallback)


def test_agent_host_takes_the_web_upstream_port_from_its_command_line() -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.__main__ import build_arg_parser

    parser = build_arg_parser()
    given = parser.parse_args(["--home", "/h", "--config", "/c", "--web-upstream-port", "18290"])
    assert given.web_upstream_port == 18290
    assert parser.parse_args(["--home", "/h", "--config", "/c"]).web_upstream_port is None


def test_native_children_carry_the_system_timezone_not_a_fixed_utc() -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
        child_timezone_name,
    )
    from services.agent_runner.agent_host.invocation.host_runtime.native import (
        native_child_environment,
    )

    env = native_child_environment(
        {"PATH": "/usr/bin"}, node="macbook-air", timezone=child_timezone_name("Asia/Shanghai")
    )
    assert env == {
        "PATH": "/usr/bin",
        "MEIVA_MACHINE_NAME": "macbook-air",
        "MEIVA_TIMEZONE": "Asia/Shanghai",
    }
    assert child_timezone_name(timezone(timedelta(hours=8))) == "UTC"
