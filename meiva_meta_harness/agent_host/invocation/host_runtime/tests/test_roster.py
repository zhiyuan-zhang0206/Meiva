import json
from dataclasses import replace
from datetime import timedelta, timezone
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.db.sqlite.schema import ensure_database
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.authority_store import (
    AgentAuthorityStore,
)
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_hosts,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    RosterCache,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.launch_args import build_arg_parser
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    ShownLabels,
    birth_displays,
)
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.peer_contract.authority import AuthorityState
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB

from ..capabilities.user.capability import UserLabels
from ..config import AgentConfig
from ..interactions.user_routing.agent_ref import with_agent_refs
from ..routes import LocalRoutes
from ..user_views.agent_label import timeline_sender_lookup
from .host_fixture import fixed_now, fixture_host, submit_chat

_ROSTER_SIZE = 1000
_OBJECT = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(dict[str, list[dict[str, JsonValue]]])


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
    node = HostLocalNode(
        home,
        home / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        darwin,
        0,
        _RejectCommitGate(),
    )
    for index in range(count + 2):
        agent = _agent(index)
        directory = home / str(agent)
        directory.mkdir()
        if index != count:
            ensure_database(
                directory / "agent.db",
                AGENT_DB,
                darwin=darwin,
                timeout_s=0,
                initialize=AgentAuthorityStore(CLUSTER, agent, node.local_node).initialize,
            )
        host = "air" if index == count + 1 else node.local_node
        record_hosts(node.host_db, node.local_node, (agent, host))
    return HostLocalWrites(node, lambda _principal, _agent: False, _NoWake())


def test_large_roster_reads_committed_placements_while_writers_hold_sqlite_locks(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _seed_roster(home, _ROSTER_SIZE, darwin=False)
    candidates = [_agent(index) for index in range(_ROSTER_SIZE + 3)]
    with (
        HOST_DB.write(writes.node.host_db, darwin=False, timeout_s=0),
        AGENT_DB.write(home / str(candidates[0]) / "agent.db", darwin=False, timeout_s=0),
    ):
        roster = list(writes.read_roster_placements(candidates))
    assert [placement.agent for placement in roster] == candidates[:_ROSTER_SIZE]
    assert all(placement.host_node == "mini" for placement in roster)
    assert not (home / str(candidates[-1])).exists()


def test_schedule_environment_is_closed_and_carries_node_machine_name(tmp_path: Path) -> None:
    from base.host.env.process_lifecycle import ProcessKind
    from base.host.env.processes import ProcessHomes, process_environment

    home = tmp_path / "node-home"
    user = tmp_path / "user"
    env = process_environment(
        ProcessKind.SCHEDULE,
        environ={
            "PATH": "/usr/bin",
            "PYTHONPATH": str(tmp_path / "foreign-source"),
            "LANG": "en_US.UTF-8",
            "HTTPS_PROXY": "http://proxy.invalid:8443",
            "BRAVE_API_KEY": "brave-fixture",
            "JINA_API_KEY": "jina-fixture",
            "DEEPSEEK_API_KEY": "deepseek-fixture",
            "ANTHROPIC_API_KEY": "model-fixture",
            "MEIVA_MACHINE_NAME": "stale-host",
            "SECRET_TOKEN": "must-be-dropped",
        },
        homes=ProcessHomes(user, home, home),
        launch_facts={
            "MEIVA_MACHINE_NAME": "codex-user",
            "TZ": "UTC",
            "MEIVA_HOST_SCHEDULE_SDK_SOCKET": str(tmp_path / "sdk.sock"),
            "MEIVA_SCHEDULE_ID": "1",
            "MEIVA_SCHEDULED_FOR": "2026-12-20T05:00:00+00:00",
        },
    )
    assert env["PATH"] == "/usr/bin"
    assert env["LANG"] == "en_US.UTF-8"
    assert env["HTTPS_PROXY"] == "http://proxy.invalid:8443"
    assert env["HOME"] == str(user)
    assert env["MEIVA_NODE_HOME"] == str(home)
    assert env["MEIVA_HOME"] == str(home)
    assert env["MEIVA_MACHINE_NAME"] == "codex-user"
    assert "PYTHONPATH" not in env
    for name in (
        "BRAVE_API_KEY",
        "JINA_API_KEY",
        "DEEPSEEK_API_KEY",
        "ANTHROPIC_API_KEY",
        "SECRET_TOKEN",
    ):
        assert name not in env


def test_meiva_harness_environment_is_closed_and_carries_proxy_and_homes(
    tmp_path: Path,
) -> None:
    from base.host.env.process_lifecycle import ProcessKind
    from base.host.env.processes import ProcessHomes, process_environment

    home = tmp_path / "host-home"
    user = tmp_path / "user"
    launch = {
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "USER": "user",
        "HTTPS_PROXY": "https://proxy.example:8443",
        "BRAVE_API_KEY": "brave-fixture",
        "ANTHROPIC_API_KEY": "ambient-model-key",
        "MEIVA_CLUSTER_SECRET": "retired-secret",
    }
    env = process_environment(
        ProcessKind.MEIVA_HARNESS,
        environ=launch,
        homes=ProcessHomes(user, home, tmp_path / "meiva-home"),
        launch_facts={"MEIVA_MACHINE_NAME": "mini", "TZ": "UTC"},
    )
    assert env == {
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "USER": "user",
        "HTTPS_PROXY": "https://proxy.example:8443",
        "HOME": str(user),
        "MEIVA_NODE_HOME": str(home),
        "MEIVA_HOME": str(tmp_path / "meiva-home"),
        "MEIVA_MACHINE_NAME": "mini",
        "TZ": "UTC",
    }


def test_host_json_credentials_file_is_a_relative_path(tmp_path: Path) -> None:
    from pydantic import ValidationError

    from meiva_meta_harness.agent_host.invocation.host_runtime.config import HostConfig

    def config(credentials_file: Path) -> HostConfig:
        return HostConfig(
            node="mini",
            cluster=CLUSTER,
            agents=[],
            port=1,
            credentials_file=credentials_file,
        )

    assert config(Path("secrets/credentials")).credentials_file == Path("secrets/credentials")
    for bad in (Path("/absolute/credentials"), Path("../credentials"), Path()):
        with pytest.raises(ValidationError, match="relative path within the host home"):
            _ = config(bad)


def test_agent_host_takes_the_web_upstream_port_from_its_command_line() -> None:
    parser = build_arg_parser()
    given = parser.parse_args(["--home", "/h", "--config", "/c", "--web-upstream-port", "18290"])
    assert given.web_upstream_port == 18290
    assert parser.parse_args(["--home", "/h", "--config", "/c"]).web_upstream_port is None


def test_meiva_harness_children_carry_the_system_timezone_not_a_fixed_utc() -> None:
    from base.clock.system_zone import zone_name as child_timezone_name
    from base.host.env.process_lifecycle import ProcessKind
    from base.host.env.processes import ProcessHomes, process_environment

    env = process_environment(
        ProcessKind.MEIVA_HARNESS,
        environ={"PATH": "/usr/bin"},
        homes=ProcessHomes(
            Path("/Users/fixture"),
            Path("/Users/fixture/.meiva/host"),
            Path("/Users/fixture/.meiva"),
        ),
        launch_facts={
            "MEIVA_MACHINE_NAME": "laptop-air",
            "TZ": child_timezone_name("Asia/Shanghai"),
        },
    )
    assert env["MEIVA_MACHINE_NAME"] == "laptop-air"
    assert env["TZ"] == "Asia/Shanghai"
    assert child_timezone_name(timezone(timedelta(hours=8))) == "UTC"


def _born(tmp_path: Path, *, display_to_user: bool) -> AgentConfig:
    return AgentConfig(
        agent=AGENT,
        host_node="mini",
        workspace=tmp_path,
        activate=True,
        display_to_user=display_to_user,
    )


def _hidden_codex_routes(tmp_path: Path) -> LocalRoutes:
    writes = fixture_host(tmp_path)

    async def lookup_alias(alias: int) -> UUID | None:
        return AGENT if alias == 9759 else None

    return LocalRoutes(
        writes,
        RecordedTurns(),
        {AGENT: Harness.CODEX},
        OriginPrincipal("user:fixture"),
        alias_for={AGENT: 9759}.get,
        birth_displays=birth_displays({AGENT: _born(tmp_path, display_to_user=False)}),
        lookup_alias=lookup_alias,
        projection=ProjectionReader(writes, now=fixed_now),
    )


async def test_roster_lists_a_hidden_codex_worker_with_its_number(tmp_path: Path) -> None:
    routes = _hidden_codex_routes(tmp_path)
    status, body = (await routes.build(None)["POST", "/host-local/roster"](b"{}"))[:2]
    assert status == 200
    (row,) = _ROWS.validate_json(body)["agents"]
    assert row == {
        "agent": str(AGENT),
        "harness": "codex",
        "node": "mini",
        "display_to_user": False,
        "label": None,
        "alias": 9759,
        "last_active_at": None,
    }


async def test_local_roster_logs_and_skips_a_row_with_an_invalid_alias(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    routes = _hidden_codex_routes(tmp_path)
    home = tmp_path / "roster"
    home.mkdir()
    agents = [_agent(index) for index in range(3)]
    routes = replace(
        routes,
        writes=_seed_roster(home, len(agents), darwin=False),
        agents=dict.fromkeys(agents, Harness.CODEX),
        alias_for={agents[1]: 0}.get,
    )
    status, body, _ = await routes.build(None)["POST", "/host-local/roster"](b"{}")
    assert status == 200
    assert [row["agent"] for row in _ROWS.validate_json(body)["agents"]] == [
        str(agents[0]),
        str(agents[2]),
    ]
    assert "skipped roster row 2" in caplog.text
    assert "alias" in caplog.text


@pytest.mark.parametrize("display_to_user", [False, True])
async def test_roster_shows_the_visibility_an_agent_was_born_with(
    tmp_path: Path, display_to_user: bool
) -> None:
    entry = _born(tmp_path, display_to_user=display_to_user)
    routes = replace(_hidden_codex_routes(tmp_path), birth_displays=birth_displays({AGENT: entry}))
    status, body = (await routes.build(None)["POST", "/host-local/roster"](b"{}"))[:2]
    assert status == 200
    (row,) = _ROWS.validate_json(body)["agents"]
    assert row["display_to_user"] is display_to_user


async def test_a_hidden_codex_worker_number_reads_its_timeline(tmp_path: Path) -> None:
    routes = _hidden_codex_routes(tmp_path)
    assert submit_chat(routes.writes, "hello worker") == 1
    route_map = with_agent_refs(routes.build(None), routes.agent_by_alias)
    timeline = route_map["POST", "/host-local/timeline"]
    by_number = await timeline(b'{"agent": 9759}')
    by_uuid = await timeline(json.dumps({"agent": str(AGENT)}).encode())
    assert by_number[0] == 200, by_number
    assert by_number[:2] == by_uuid[:2]
    assert _OBJECT.validate_json(by_number[1])["items"] is not None


async def test_user_label_overrides_the_birth_label_in_the_roster(tmp_path: Path) -> None:
    routes = _hidden_codex_routes(tmp_path)
    routes = replace(routes, labels=UserLabels({AGENT: "Born"}.get))
    route_map = with_agent_refs(routes.build(None), routes.agent_by_alias)
    shown = ShownLabels(routes.writes, {AGENT: "Born"}.get, lambda _agent: False)
    sender = timeline_sender_lookup(shown, {AGENT: 9759}.get)

    async def roster_label() -> JsonValue:
        status, body = (await route_map["POST", "/host-local/roster"](b"{}"))[:2]
        assert status == 200
        (row,) = _ROWS.validate_json(body)["agents"]
        return row["label"]

    async def label(agent: JsonValue, text: str) -> tuple[int, dict[str, JsonValue]]:
        body = json.dumps({"agent": agent, "label": text}).encode()
        status, raw = (await route_map["POST", "/host-local/label"](body))[:2]
        return status, _OBJECT.validate_json(raw)

    assert await roster_label() == "Born"
    assert (shown(AGENT), sender(AGENT)) == ("Born", ("Born", 9759))
    assert await label(9759, "  Reviewer  ") == (200, {"agent": str(AGENT), "label": "Reviewer"})
    assert await roster_label() == "Reviewer"
    assert (shown(AGENT), sender(AGENT)[0]) == ("Reviewer", "Reviewer")
    assert await label(str(AGENT), "Second") == (200, {"agent": str(AGENT), "label": "Second"})
    assert await label(9759, "") == (200, {"agent": str(AGENT), "label": None})
    assert await roster_label() is None
    assert shown.read((AGENT,)) == {AGENT: None}
    status, refused = await label(9759, "two\nlines")
    assert status == 400, refused
    assert await roster_label() is None


def test_a_cached_roster_opens_only_the_agent_databases_that_changed(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _seed_roster(home, 3, darwin=False)
    agents = [_agent(index) for index in range(3)]
    opened: list[UUID] = []

    def project(agent: UUID, _conn: object, state: AuthorityState) -> UUID:
        opened.append(agent)
        return state.agent

    cache = RosterCache[UUID]()

    def read() -> list[UUID]:
        return list(writes.read_roster_snapshots(agents, project, cache=cache))

    first = read()
    _ = read()  # a read may checkpoint the WAL once; the stamps settle after it
    opened.clear()
    assert read() == first
    assert opened == []
    with AGENT_DB.write(home / str(agents[1]) / "agent.db", darwin=False, timeout_s=0) as conn:
        _ = conn.execute("CREATE TABLE roster_probe (x INTEGER)")
    assert read() == first
    assert opened == [agents[1]]


def test_a_roster_leaves_out_an_agent_whose_database_is_still_being_created(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _seed_roster(home, 1, darwin=False)
    ready, born = _agent(0), _agent(1)  # `born` is registered here and has no database yet
    cache = RosterCache[UUID]()

    def read() -> list[UUID]:
        return list(
            writes.read_roster_snapshots(
                (ready, born), lambda agent, _conn, _state: agent, cache=cache
            )
        )

    database = home / str(born) / "agent.db"
    database.touch(mode=0o600)
    assert read() == [ready]
    during: list[list[UUID]] = []
    authority = AgentAuthorityStore(CLUSTER, born, writes.node.local_node)

    def initialize(conn: Connection) -> None:
        authority.initialize(conn)
        during.append(read())

    ensure_database(database, AGENT_DB, darwin=False, timeout_s=0, initialize=initialize)
    assert during == [[ready]]
    assert read() == [ready, born]
