import json
from dataclasses import replace
from datetime import timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.inbox.host_write import OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.authority import AuthorityState
from base.cluster.authority.peer_contract.authority_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_hosts
from base.db.sqlite.write import write_transaction
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    RosterCache,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)

from ..config import AgentConfig, DirectoryFacts, ManagedBirthFacts
from ..interactions.operator_routing.agent_ref import with_agent_refs
from ..interactions.operator_routing.label_route import OperatorLabels
from ..interactions.timeline_turn import timeline_sender_lookup
from ..peer.agent_label import ShownLabels, birth_displays
from ..routes import LocalRoutes
from .host_fixture import fixed_now, fixed_reply, fixture_host, submit_chat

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
            authority = AgentAuthorityStore(CLUSTER, agent, node.local_node)
            with write_transaction(directory / "agent.db", darwin=darwin, timeout_s=0) as conn:
                authority.create_schema(conn)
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
        write_transaction(writes.node.host_db, darwin=False, timeout_s=0),
        write_transaction(home / str(candidates[0]) / "agent.db", darwin=False, timeout_s=0),
    ):
        roster = list(writes.read_roster_placements(candidates))
    assert [placement.agent for placement in roster] == candidates[:_ROSTER_SIZE]
    assert all(placement.host_node == "mini" for placement in roster)
    assert not (home / str(candidates[-1])).exists()


def test_build_schedule_environment_injects_node_machine_name(tmp_path: Path) -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
        build_schedule_environment,
    )

    home = tmp_path / "node-home"
    env = build_schedule_environment(
        {
            "PATH": "/usr/bin",
            "LANG": "en_US.UTF-8",
            "BRAVE_API_KEY": "brave-fixture",
            "JINA_API_KEY": "jina-fixture",
            "DEEPSEEK_API_KEY": "deepseek-fixture",
            "MEIVA_MACHINE_NAME": "stale-host",
            "SECRET_TOKEN": "must-be-dropped",
        },
        home=home,
        node="codex-wuji",
    )
    assert env == {
        "PATH": "/usr/bin",
        "LANG": "en_US.UTF-8",
        "BRAVE_API_KEY": "brave-fixture",
        "JINA_API_KEY": "jina-fixture",
        "DEEPSEEK_API_KEY": "deepseek-fixture",
        "HOME": str(home),
        "MEIVA_HOME": str(home),
        "MEIVA_MACHINE_NAME": "codex-wuji",
    }


def test_build_harness_environment_carries_web_keys_and_no_cli_credential(
    tmp_path: Path,
) -> None:
    from base.host.credentials import HostCredentials
    from services.agent_runner.agent_host.invocation.provider.host_turn import (
        build_harness_environment,
    )

    launch = {
        "PATH": "/usr/bin",
        "CLAUDE_CODE_OAUTH_TOKEN": "ambient-token",
        "OPENAI_API_KEY": "ambient-key",
        "HTTPS_PROXY": "https://proxy.example:8443",
    }
    environment = build_harness_environment(
        tmp_path / "user",
        launch,
        HostCredentials(
            {
                "CLAUDE_CODE_OAUTH_TOKEN": "file-token",
                "OPENAI_API_KEY": "file-key",
                "BRAVE_API_KEY": "brave-fixture",
            }
        ),
    )
    assert environment == {
        "PATH": "/usr/bin",
        "HTTPS_PROXY": "https://proxy.example:8443",
        "HOME": str(tmp_path / "user"),
        "BRAVE_API_KEY": "brave-fixture",
    }
    without_credentials = build_harness_environment(
        tmp_path / "user",
        launch,
        HostCredentials({"OPENAI_API_KEY": "file-key"}),
    )
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in without_credentials
    assert "OPENAI_API_KEY" not in without_credentials


def test_build_harness_environment_delivers_web_keys_only_from_host_credentials(
    tmp_path: Path,
) -> None:
    from base.host.credentials import HostCredentials
    from services.agent_runner.agent_host.invocation.provider.host_turn import (
        build_harness_environment,
    )

    launch = {
        "PATH": "/usr/bin",
        "BRAVE_API_KEY": "ambient-brave",
        "JINA_API_KEY": "ambient-jina",
        "DEEPSEEK_API_KEY": "ambient-deepseek",
        "OPENAI_API_KEY": "ambient-model-key",
    }
    credentials = HostCredentials(
        {
            "BRAVE_API_KEY": "brave-fixture",
            "JINA_API_KEY": "jina-fixture",
            "DEEPSEEK_API_KEY": "deepseek-fixture",
            "OPENAI_API_KEY": "model-fixture",
        }
    )
    environment = build_harness_environment(tmp_path / "user", launch, credentials)
    assert {
        key: environment[key] for key in ("BRAVE_API_KEY", "JINA_API_KEY", "DEEPSEEK_API_KEY")
    } == {
        "BRAVE_API_KEY": "brave-fixture",
        "JINA_API_KEY": "jina-fixture",
        "DEEPSEEK_API_KEY": "deepseek-fixture",
    }
    assert "OPENAI_API_KEY" not in environment
    without_keys = build_harness_environment(tmp_path / "user", launch, HostCredentials({}))
    assert not any(
        key in without_keys for key in ("BRAVE_API_KEY", "JINA_API_KEY", "DEEPSEEK_API_KEY")
    )


def test_the_sdk_child_environment_gets_web_keys_from_the_host_credentials_file(
    tmp_path: Path,
) -> None:
    import os

    from base.host.credentials import read_host_credentials
    from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
        build_schedule_environment,
    )
    from services.agent_runner.agent_host.invocation.host_runtime.serve.meiva_harness import (
        meiva_harness_child_environment,
    )
    from services.agent_runner.agent_host.invocation.provider.host_turn import (
        build_harness_environment,
    )

    home = tmp_path.resolve() / "home"
    home.mkdir()
    credentials_file = home / "credentials"
    _ = credentials_file.write_text(
        "BRAVE_API_KEY=brave-fixture\n"
        "JINA_API_KEY=jina-fixture\n"
        "DEEPSEEK_API_KEY=deepseek-fixture\n",
        encoding="utf-8",
    )
    credentials_file.chmod(0o600)
    credentials = read_host_credentials(home, Path("credentials"), uid=os.geteuid())
    launch = {
        "PATH": "/usr/bin:/bin",
        "BRAVE_API_KEY": "ambient-brave",
        "JINA_API_KEY": "ambient-jina",
        "DEEPSEEK_API_KEY": "ambient-deepseek",
    }
    harness_env = build_harness_environment(tmp_path / "user", launch, credentials)
    exec_env = meiva_harness_child_environment(
        build_schedule_environment(harness_env, home=home, node="mini"),
        node="mini",
        timezone="UTC",
    )
    for environment in (harness_env, exec_env):
        assert {
            name: environment[name]
            for name in ("BRAVE_API_KEY", "JINA_API_KEY", "DEEPSEEK_API_KEY")
        } == {
            "BRAVE_API_KEY": "brave-fixture",
            "JINA_API_KEY": "jina-fixture",
            "DEEPSEEK_API_KEY": "deepseek-fixture",
        }


def test_host_json_credentials_file_is_a_relative_path(tmp_path: Path) -> None:
    from pydantic import ValidationError

    from services.agent_runner.agent_host.invocation.host_runtime.config import NodeConfig

    def config(credentials_file: Path) -> NodeConfig:
        return NodeConfig(
            node="mini",
            cluster=CLUSTER,
            agents=[],
            port=1,
            local_token_file=tmp_path / "token",
            credentials_file=credentials_file,
        )

    assert config(Path("secrets/credentials")).credentials_file == Path("secrets/credentials")
    for bad in (Path("/absolute/credentials"), Path("../credentials"), Path()):
        with pytest.raises(ValidationError, match="relative path within the host home"):
            _ = config(bad)


def test_agent_host_takes_the_web_upstream_port_from_its_command_line() -> None:
    from services.agent_runner.agent_host.invocation.host_runtime.__main__ import build_arg_parser

    parser = build_arg_parser()
    given = parser.parse_args(["--home", "/h", "--config", "/c", "--web-upstream-port", "18290"])
    assert given.web_upstream_port == 18290
    assert parser.parse_args(["--home", "/h", "--config", "/c"]).web_upstream_port is None


def test_meiva_harness_children_carry_the_system_timezone_not_a_fixed_utc() -> None:
    from base.clock.system_zone import zone_name as child_timezone_name
    from services.agent_runner.agent_host.invocation.host_runtime.serve.meiva_harness import (
        meiva_harness_child_environment,
    )

    env = meiva_harness_child_environment(
        {"PATH": "/usr/bin"}, node="macbook-air", timezone=child_timezone_name("Asia/Shanghai")
    )
    assert env == {
        "PATH": "/usr/bin",
        "MEIVA_MACHINE_NAME": "macbook-air",
        "TZ": "Asia/Shanghai",
    }
    assert child_timezone_name(timezone(timedelta(hours=8))) == "UTC"


def _hidden_codex_routes(tmp_path: Path) -> tuple[LocalRoutes, HostTurnExecutor]:
    writes = fixture_host(tmp_path)

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        return fixed_reply("done")

    turns = HostTurnExecutor(writes, execute, fixed_now)
    # Production births reserve the number in the host's number store, which `lookup_number` reads.
    worker = ManagedBirthFacts(receipt="c" * 64, alias=9759, display_to_user=False)
    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CODEX},
        OriginPrincipal("operator:fixture"),
        managed_births={AGENT: worker},
        birth_displays=birth_displays((), {AGENT: worker}),
        lookup_number={9759: AGENT}.get,
    )
    return routes, turns


async def test_roster_lists_a_hidden_codex_worker_with_its_number(tmp_path: Path) -> None:
    routes, _ = _hidden_codex_routes(tmp_path)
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
    }


async def test_local_roster_logs_and_skips_a_row_with_an_invalid_alias(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    routes, _ = _hidden_codex_routes(tmp_path)
    home = tmp_path / "roster"
    home.mkdir()
    agents = [_agent(index) for index in range(3)]
    routes = replace(
        routes,
        writes=_seed_roster(home, len(agents), darwin=False),
        agents=dict.fromkeys(agents, Harness.CODEX),
        aliases=LegacyAgentAliases({}, {agents[1]: 0}),
    )
    status, body, _ = await routes.build(None)["POST", "/host-local/roster"](b"{}")
    assert status == 200
    assert [row["agent"] for row in _ROWS.validate_json(body)["agents"]] == [
        str(agents[0]),
        str(agents[2]),
    ]
    assert "skipped roster row 2" in caplog.text
    assert "alias" in caplog.text


def _directory_import(tmp_path: Path, *, display_to_user: bool) -> AgentConfig:
    return AgentConfig(
        agent=AGENT,
        host_node="mini",
        workspace=tmp_path,
        activate=True,
        directory_facts=DirectoryFacts(
            label="Update smoke test",
            spawner="user",
            display_to_user=display_to_user,
            last_active_at=fixed_now(),
        ),
    )


@pytest.mark.parametrize("display_to_user", [False, True])
async def test_roster_shows_the_visibility_a_directory_import_was_born_with(
    tmp_path: Path, display_to_user: bool
) -> None:
    routes, _ = _hidden_codex_routes(tmp_path)
    entry = _directory_import(tmp_path, display_to_user=display_to_user)
    assert entry.birth_display_to_user() is display_to_user
    routes = replace(routes, managed_births={}, birth_displays=birth_displays([entry], {}))
    status, body = (await routes.build(None)["POST", "/host-local/roster"](b"{}"))[:2]
    assert status == 200
    (row,) = _ROWS.validate_json(body)["agents"]
    assert row["display_to_user"] is display_to_user


async def test_a_hidden_codex_worker_number_reads_its_timeline(tmp_path: Path) -> None:
    routes, turns = _hidden_codex_routes(tmp_path)
    assert submit_chat(routes.writes, "hello worker") == 1
    assert await turns.run_next(AGENT) is not None
    route_map = with_agent_refs(routes.build(None), routes.agent_by_alias)
    timeline = route_map["POST", "/host-local/timeline"]
    by_number = await timeline(b'{"agent": 9759}')
    by_uuid = await timeline(json.dumps({"agent": str(AGENT)}).encode())
    assert by_number[0] == 200, by_number
    assert by_number[:2] == by_uuid[:2]
    assert _OBJECT.validate_json(by_number[1])["entries"]


async def test_operator_label_overrides_the_birth_label_in_the_roster(tmp_path: Path) -> None:
    routes, _ = _hidden_codex_routes(tmp_path)
    published: list[UUID] = []
    routes = replace(routes, labels=OperatorLabels({AGENT: "Born"}.get, published.append))
    route_map = with_agent_refs(routes.build(None), routes.agent_by_alias)
    shown = ShownLabels(routes.writes, {AGENT: "Born"}.get)
    sender = timeline_sender_lookup(shown, {}, None, None)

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
    assert (shown(AGENT), sender(AGENT)[0]) == ("Born", "Born")
    assert await label(9759, "  Reviewer  ") == (200, {"agent": str(AGENT), "label": "Reviewer"})
    assert await roster_label() == "Reviewer"
    assert (shown(AGENT), sender(AGENT)[0]) == ("Reviewer", "Reviewer")
    assert published == [AGENT]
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
    with write_transaction(home / str(agents[1]) / "agent.db", darwin=False, timeout_s=0) as conn:
        _ = conn.execute("CREATE TABLE roster_probe (x INTEGER)")
    assert read() == first
    assert opened == [agents[1]]
