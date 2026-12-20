import hashlib
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Never
from uuid import UUID

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter, ValidationError

from base.agents.inbox.host_write import OperationKey, OriginPrincipal
from base.agents.to_user.steps.host_store import write_agent_steps
from base.api_contracts.agent_contract import Harness
from base.api_contracts.agent_roster import RosterAgent
from base.api_contracts.ask import AskBatch, AskQuestion
from base.api_contracts.question import QuestionType, TextQuestion
from base.api_contracts.user_delivery import AgentStepsSnapshot, StepItemIn
from base.api_contracts.web.commands import CommandsResponse
from base.api_contracts.web.session import REQUEST_VERIFICATION_FAILED, BrowserError
from base.cluster.authority.peer_contract.legacy_aliases import LegacyAgentAliases
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.peer_contract.trust import canonical_json
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from base.daemon.health import RouteHandler
from base.lm.harness import ContextUsage
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentHome
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.external.host_commands import HostCommands
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    UserSubmit,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from services.agent_runner.agent_host.invocation.host_runtime.interactions.usage_ledger import (
    HostUsageLedgerService,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.directory import PeerDirectory
from services.agent_runner.agent_host.invocation.host_runtime.peer.user_activity import (
    UserActivity,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.user_relay import (
    UserRelay,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.user_wire import (
    USER_AGENTS_PATH,
    USER_DIRECTORY_PATH,
    USER_PEER_PATH,
    USER_ROSTER_PATH,
    LiveUserAgent,
    PeerDirectoryRequest,
)
from services.agent_runner.agent_host.invocation.host_runtime.routes import (
    LocalRoutes,
    local_user_routes,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import price_usage_row
from services.agent_runner.agent_host.invocation.settlement.usage_rows import upsert_usage_rows
from services.agent_runner.browser_http.app import create_browser_app
from services.agent_runner.browser_http.server import local_route_caller

_NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
_RELAY_AGENT = UUID("0190a000-0000-7000-8000-000000000305")
_JSON_OBJ = TypeAdapter(dict[str, object])
_OPEN = TypeAdapter(dict[str, list[dict[str, object]]])


class _NoWake:
    def wake(self, agent: UUID) -> None:
        _ = agent


def _no_schedules(_agent: UUID) -> tuple[()]:
    return ()


class _NoDelivery:
    def __init__(self) -> None:
        self.compactions: list[tuple[UUID, str]] = []

    def running_turn_id(self, agent: UUID) -> str | None:
        del agent
        return None

    def queue_compact(self, agent: UUID, operation_key: str) -> None:
        self.compactions.append((agent, operation_key))

    def request_cancel(
        self, agent: UUID, *, turn_id: str, authorize: HostScopeCheck | None = None
    ) -> bool:
        del agent, turn_id, authorize
        raise AssertionError("this relay test does not cancel turns")

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> Never:
        del agent, inbox_id, authorize
        raise AssertionError("this relay test does not read completed replies")


def _build_node(
    home: Path,
    node_name: str,
    *,
    host_node: str,
    known_hosts: frozenset[str] = frozenset({"mini", "air"}),
) -> HostLocalWrites:
    home.mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(home, home / "host.db", CLUSTER, known_hosts, node_name, False, 2, Lock())
    writes = HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    (home / str(_RELAY_AGENT)).mkdir(parents=True, exist_ok=True)
    if node_name == host_node:
        writes.activate(_RELAY_AGENT)
        record_local(writes.node.host_db, writes.node.local_node, _RELAY_AGENT)
    else:
        record_host(writes.node.host_db, _RELAY_AGENT, host_node, local_node=node_name)
        writes.activate(_RELAY_AGENT)
    return writes


def _build_remote_host_relay(
    tmp_path: Path,
    *,
    harness: Harness = Harness.CLAUDE_CODE,
    context_usage: Callable[[UUID], ContextUsage | None] | None = None,
    known_hosts: frozenset[str] = frozenset({"mini", "air"}),
) -> tuple[LocalRoutes, UserRelay]:
    writes_b = _build_node(tmp_path / "node-b", "mini", host_node="mini", known_hosts=known_hosts)
    prices = PriceBook(load_archive(), {})
    with writes_b.local_turn_transaction(_RELAY_AGENT, write=True) as (conn, _):
        _ = write_agent_steps(
            conn,
            [
                StepItemIn(title="Collect metrics", status="done"),
                StepItemIn(title="Waiting for user approval to deploy", status="in_progress"),
            ],
            goal="Collect metrics and deploy after approval",
            now=_NOW,
        )
        _ = upsert_usage_rows(
            conn,
            [
                price_usage_row(
                    call_id="mini-30m",
                    turn_inbox_id=1,
                    occurred_at=_NOW - timedelta(minutes=30),
                    source="claude_code",
                    raw_model="claude-sonnet-5-5",
                    calls=1,
                    tokens_in=10_000,
                    tokens_out=1_000,
                    tokens_reasoning=0,
                    cache_read=5_000,
                    cache_write_5m=0,
                    cache_write_1h=0,
                    cache_write_30m=0,
                    prices=prices,
                ),
                price_usage_row(
                    call_id="mini-5h",
                    turn_inbox_id=2,
                    occurred_at=_NOW - timedelta(hours=5),
                    source="codex",
                    raw_model="gpt-6-sol",
                    calls=1,
                    tokens_in=4_000,
                    tokens_out=500,
                    tokens_reasoning=0,
                    cache_read=2_000,
                    cache_write_5m=0,
                    cache_write_1h=0,
                    cache_write_30m=0,
                    prices=prices,
                ),
            ],
        )
    usage_b = HostUsageLedgerService(
        writes=writes_b,
        now=lambda: _NOW,
        lookup_alias=lambda _agent: 405,
    )
    routes_b = LocalRoutes(
        writes_b,
        _NoDelivery(),
        {_RELAY_AGENT: harness},
        OriginPrincipal(f"user:{writes_b.node.cluster_id}"),
        projection=ProjectionReader(writes_b, now=lambda: _NOW),
        aliases=LegacyAgentAliases({405: _RELAY_AGENT}, {_RELAY_AGENT: 405}),
        steps=HostSteps(writes_b, lambda: _NOW),
        questions=_asked(writes_b),
        usage_activity=lambda agent, hours, authorize: usage_b.query_activity(
            agent, hours=hours, authorize=authorize
        ),
    )
    activity_b = UserActivity(
        writes_b,
        {_RELAY_AGENT: harness},
        None,
        _no_schedules,
        {},
        {},
        lambda _: 0,
        context_usage=context_usage,
        running_turn_id=lambda _agent: None,
    )
    return routes_b, UserRelay(
        writes_b,
        routes_b.apply_user,
        lambda: (_RELAY_AGENT,),
        None,
        lambda: _NOW,
        activity_b.read,
        activity_b.children,
        agent_rows=routes_b.read_agent_rows,
    )


def _asked(writes: HostLocalWrites) -> HostQuestions:
    questions = HostQuestions(writes, lambda: _NOW)
    batch = AskBatch(
        questions=[AskQuestion(title="Ship it?", question=TextQuestion(type=QuestionType.TEXT))]
    )
    _ = questions.ask(_RELAY_AGENT, batch, OperationKey("ask-1"), lambda _conn: None)
    return questions


def test_host_model_is_optional_and_preserves_explicit_default_effort() -> None:
    row: dict[str, object] = {
        "agent": str(AGENT),
        "harness": "codex",
        "node": "mini",
        "capabilities": {"submit": True, "stop": True},
    }
    current = LiveUserAgent.model_validate_json(canonical_json(row))
    assert "host_model" not in current.model_dump(mode="json")

    facts = {"model": "gpt-5.6", "reasoning_effort": None}
    current = LiveUserAgent.model_validate_json(canonical_json({**row, "host_model": facts}))
    assert current.model_dump(mode="json")["host_model"] == facts
    for invalid in (
        {"model": "gpt-5.6"},
        {"model": " ", "reasoning_effort": None},
        {**facts, "credential": "not-display-metadata"},
    ):
        with pytest.raises(ValidationError):
            _ = LiveUserAgent.model_validate_json(canonical_json({**row, "host_model": invalid}))


async def _serve_peer(relay: UserRelay, request: httpx.Request) -> tuple[int, bytes, str]:
    handlers = {
        USER_PEER_PATH: relay.receive,
        USER_DIRECTORY_PATH: relay.receive_directory,
        USER_ROSTER_PATH: relay.receive_roster,
        USER_AGENTS_PATH: relay.receive_agents,
    }
    return await handlers[request.url.path](request.content)


@asynccontextmanager
async def _relay_http(
    tmp_path: Path,
    *,
    stale_home: AgentHome | None = None,
    routes_out: dict[tuple[str, str], RouteHandler] | None = None,
    peers: frozenset[str] = frozenset({"mini"}),
    legacy_live_roster: bytes | None = None,
    context_usage: Callable[[UUID], ContextUsage | None] | None = None,
    receiver_hosts: frozenset[str] = frozenset({"mini", "air"}),
) -> "AsyncGenerator[httpx.AsyncClient]":
    _, relay_b = _build_remote_host_relay(
        tmp_path, context_usage=context_usage, known_hosts=receiver_hosts
    )
    writes_a = _build_node(tmp_path / "node-a", "air", host_node="mini")

    async def peer_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == USER_ROSTER_PATH and legacy_live_roster is not None:
            return httpx.Response(200, stream=httpx.ByteStream(legacy_live_roster))
        status, body, content_type = await _serve_peer(relay_b, request)
        return httpx.Response(
            status, stream=httpx.ByteStream(body), headers={"Content-Type": content_type}
        )

    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(transport=httpx.MockTransport(peer_handler))
        )
        exchange = AgentMessagePeerExchange(client, lambda _node: httpx.URL("https://mini.local"))
        routes_a = LocalRoutes(
            writes_a,
            _NoDelivery(),
            {},
            OriginPrincipal(f"user:{writes_a.node.cluster_id}"),
            projection=ProjectionReader(writes_a, now=lambda: _NOW),
        )
        activity_a = UserActivity(
            writes_a,
            {},
            None,
            _no_schedules,
            {},
            {},
            lambda _: 0,
            context_usage=context_usage,
            running_turn_id=lambda _agent: None,
        )
        directory = PeerDirectory(exchange, "air", frozenset({"mini"}))
        if stale_home is not None:
            directory.homes[_RELAY_AGENT] = stale_home
        relay_a = UserRelay(
            writes_a,
            routes_a.apply_user,
            tuple,
            exchange,
            lambda: _NOW,
            activity_a.read,
            activity_a.children,
            peer_nodes=peers,
            directory=directory,
        )
        token = "t" * 40
        handlers_a = local_user_routes(routes_a, None, relay_a)
        if routes_out is not None:
            routes_out.update(handlers_a)
        app = create_browser_app(
            local_route_caller(handlers_a),
            gateway_token_digest=hashlib.sha256(token.encode("ascii")).hexdigest(),
            monotonic=lambda: 100.0,
            wall_clock=_NOW.timestamp,
            mint_session=lambda: "s" * 40,
        )
        yield await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:8280",
                headers={"Authorization": f"Bearer {token}"},
            )
        )


async def test_live_roster_skips_a_blank_label_from_an_old_peer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Reply emitted by the ed5521a3b3 peer roster handler for these three labels.
    agents = [f"0198c1a0-0000-7000-8000-{index:012x}" for index in range(3)]
    capabilities = dict.fromkeys(
        (
            "activity",
            "advance_chat_seen",
            "attachments",
            "clear_chat_unread",
            "mark_chat_unread",
            "set_chat_visibility",
            "stop",
            "submit",
            "workspace_files",
        ),
        True,
    )
    rows = [
        {
            "agent": agent,
            "alias": None,
            "capabilities": capabilities,
            "harness": "meiva",
            "label": label,
            "node": "mini",
            "status": "idling",
        }
        for agent, label in zip(agents, ("First", "   ", "Third"), strict=True)
    ]
    reply = canonical_json({"node": "mini", "agents": rows})
    async with _relay_http(tmp_path, legacy_live_roster=reply) as http:
        response = await http.get("/api/chat/live/agents")
    assert response.status_code == 200
    assert _JSON_OBJ.validate_json(response.content) == {"agents": [rows[0], rows[2]]}
    warnings = [msg for msg in caplog.messages if "skipped live roster row" in msg]
    assert len(warnings) == 1
    assert "Peer mini skipped live roster row 2" in warnings[0]
    assert "label" in warnings[0]


async def test_browser_keeps_a_peer_refusal_at_403(tmp_path: Path) -> None:
    async with _relay_http(
        tmp_path, stale_home=AgentHome("mini"), receiver_hosts=frozenset({"mini"})
    ) as http:
        response = await http.get(f"/api/agents/{_RELAY_AGENT}/activity")
    assert response.status_code == 403
    assert BrowserError.model_validate_json(response.content).code == REQUEST_VERIFICATION_FAILED


async def test_cross_node_browser_http_activity_relay(tmp_path: Path) -> None:
    async with _relay_http(tmp_path) as http:
        r_1h = await http.get(f"/api/agents/{_RELAY_AGENT}/activity?hours=1")
        assert r_1h.status_code == 200
        data_1h = _JSON_OBJ.validate_json(r_1h.content)
        cost_1h = data_1h["cost"]
        assert isinstance(cost_1h, dict)
        assert (data_1h["agent_id"], data_1h["window_hours"], cost_1h["llm_calls"]) == (405, 1, 1)
        assert (cost_1h["tokens_in"], cost_1h["cache_hit_pct"]) == (10_000, 50.0)
        assert isinstance(cost_1h["cost_usd_subscription"], float)
        assert cost_1h["cost_usd_subscription"] > 0

        r_all = await http.get(f"/api/agents/{_RELAY_AGENT}/activity")
        assert r_all.status_code == 200
        data_all = _JSON_OBJ.validate_json(r_all.content)
        cost_all = data_all["cost"]
        assert isinstance(cost_all, dict)
        assert (data_all["window_hours"], data_all["applied_window_hours"]) == (None, None)
        assert (cost_all["llm_calls"], cost_all["tokens_in"], cost_all["tokens_out"]) == (
            2,
            14_000,
            1_500,
        )


async def test_cross_node_browser_http_steps_relay(tmp_path: Path) -> None:
    async with _relay_http(tmp_path) as http:
        r_steps = await http.get(f"/api/agents/{_RELAY_AGENT}/steps")
        assert r_steps.status_code == 200
        snap = AgentStepsSnapshot.model_validate_json(r_steps.content)
        assert snap.goal == "Collect metrics and deploy after approval"
        assert [step.title for step in snap.steps] == [
            "Collect metrics",
            "Waiting for user approval to deploy",
        ]
        assert snap.steps[1].status == "in_progress"
        assert snap.updated_at == _NOW

        # A browser tab from before the placement generation was removed still names one.
        r_old_tab = await http.get(f"/api/agents/{_RELAY_AGENT}/steps?generation=0")
        assert r_old_tab.status_code == 200
        assert AgentStepsSnapshot.model_validate_json(r_old_tab.content) == snap


# meiva:note
# The user names only the agent: the ingress host finds the owning node in the peer directory,
# whether it asks the peers first or already holds the route (the CLI's `meiva agents questions`
# and `answer`).
@pytest.mark.parametrize(
    "stale_home", [None, AgentHome("mini")], ids=["fresh-directory", "cached-directory"]
)
async def test_cross_node_questions_are_relayed_to_the_owning_node(
    tmp_path: Path, stale_home: AgentHome | None
) -> None:
    async with _relay_http(tmp_path, stale_home=stale_home) as http:
        read = await http.get(f"/api/agents/{_RELAY_AGENT}/questions")
        assert read.status_code == 200
        open_questions = _OPEN.validate_json(read.content)["open"]
        assert [question["title"] for question in open_questions] == ["Ship it?"]
        answers = {"expected_ids": [1], "results": [{"id": 1, "reply": "yes"}]}
        submission = {
            "operation_key": "node-send-v2:00000000-0000-4000-8000-00000000f01e",
            "answers": answers,
        }
        settled = await http.post(f"/api/agents/{_RELAY_AGENT}/questions/answers", json=submission)
        assert settled.status_code == 200, settled.content
        timeline = await http.get(f"/api/agents/{_RELAY_AGENT}/timeline")
        assert timeline.status_code == 200, timeline.content
        entries = TypeAdapter(list[dict[str, JsonValue]]).validate_python(
            _JSON_OBJ.validate_json(timeline.content)["entries"]
        )
        (reply,) = entries
        assert reply["input_source"] == "user"
        assert reply["input"] == 'Re: question #1 "Ship it?"\n\nAnswer: yes'
        after = await http.get(f"/api/agents/{_RELAY_AGENT}/questions")
        assert _JSON_OBJ.validate_json(after.content)["open"] == []


# meiva:note
# `meiva agents configure` posts to the local host only; the host routes it to the node that runs
# the agent. Node B answers here (it has no external-harness runtime), which proves the call left
# node A instead of failing there.
async def test_configure_is_relayed_to_the_owning_node(tmp_path: Path) -> None:
    handlers: dict[tuple[str, str], RouteHandler] = {}
    async with _relay_http(tmp_path, routes_out=handlers):
        agent = str(_RELAY_AGENT)
        configure = canonical_json({"agent": agent, "override": None})
        status, raw, _ = await handlers["POST", "/host-local/agents/runtime"](configure)
        assert (status, _JSON_OBJ.validate_json(raw)) == (
            404,
            {"error": "runtime overrides need an external harness host"},
        )


# meiva:note
# `meiva agents ls` reads `GET /api/agents` on one node and lists the whole cluster: each peer's
# own roster rows arrive through `/host-local/user-peer-agents`, each naming its node, and a
# peer that does not answer for itself is named in `incomplete_nodes`, never silently left out.
async def test_the_roster_lists_every_peer_and_names_an_incomplete_one(tmp_path: Path) -> None:
    async with _relay_http(tmp_path, peers=frozenset({"mini", "ghost"})) as http:
        response = await http.get("/api/agents")
        assert response.status_code == 200, response.content
        roster = _JSON_OBJ.validate_json(response.content)
    assert roster["agents"] == [
        {
            "agent": str(_RELAY_AGENT),
            "harness": "claude_code",
            "node": "mini",
            "display_to_user": True,
            "alias": 405,
            "label": None,
        }
    ]
    assert roster["incomplete_nodes"] == ["ghost"]


async def test_a_peer_that_cannot_list_its_agents_logs_and_returns_the_reason(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _, relay_b = _build_remote_host_relay(tmp_path)

    async def bad_roster() -> tuple[RosterAgent, ...]:
        raise ValueError("roster snapshot failed")

    broken = replace(relay_b, agent_rows=bad_roster)
    request = PeerDirectoryRequest(ingress="air").wire()
    status, body, _ = await broken.receive_agents(request)
    assert status == 500
    assert "roster snapshot failed" in body.decode()
    assert "roster snapshot failed" in caplog.text


async def test_peer_inventory_skips_only_the_bad_row_from_a_responding_host(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _, relay = _build_remote_host_relay(tmp_path)
    node = "air"
    first = {
        "agent": str(_RELAY_AGENT),
        "node": node,
        "harness": "codex",
        "display_to_user": False,
        "alias": None,
        "label": None,
    }
    second = {**first, "agent": "0190a000-0000-7000-8000-000000000306", "alias": 306}

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == USER_AGENTS_PATH
        reply = canonical_json(
            {"node": node, "agents": [first, {**first, "display_to_user": "no"}, second]}
        )
        return httpx.Response(200, stream=httpx.ByteStream(reply))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        exchange = AgentMessagePeerExchange(client, lambda target: httpx.URL(f"http://{target}"))
        peers, failed = await replace(
            relay, peer_nodes=frozenset({node}), exchange=exchange
        ).peer_agent_rows()
    assert [str(row.agent) for row in peers[node]] == [first["agent"], second["agent"]]
    assert not failed
    assert "Peer air skipped roster row 2" in caplog.text
    assert "display_to_user" in caplog.text


async def test_local_questions_are_served_at_the_current_placement(tmp_path: Path) -> None:
    routes_b, relay_b = _build_remote_host_relay(tmp_path)
    hints: list[UUID] = []
    assert routes_b.questions is not None
    writes = replace(routes_b.writes, hint_client=hints.append)
    routes_b = replace(
        routes_b, writes=writes, questions=replace(routes_b.questions, writes=writes)
    )
    handlers = local_user_routes(routes_b, None, relay_b)
    body = canonical_json({"agent": str(_RELAY_AGENT)})
    status, raw, _ = await handlers["POST", "/host-local/questions"](body)
    assert status == 200
    open_questions = _OPEN.validate_json(raw)["open"]
    assert [question["id"] for question in open_questions] == [1]
    status, raw, _ = await handlers["POST", "/host-local/steps"](body)
    assert status == 200
    snapshot = AgentStepsSnapshot.model_validate_json(raw)
    assert snapshot.goal == "Collect metrics and deploy after approval"
    assert snapshot.steps[0].title == "Collect metrics"
    key = "node-send-v2:00000000-0000-4000-8000-00000000f01f"
    answer = {"expected_ids": [1], "results": [{"id": 1}]}
    submission = canonical_json(
        {"agent": str(_RELAY_AGENT), "operation_key": key, "answers": answer}
    )
    status, raw, _ = await handlers["POST", "/host-local/answer_questions"](submission)
    assert status == 200, raw
    status, replay, _ = await handlers["POST", "/host-local/answer_questions"](submission)
    assert status == 200, replay
    assert hints == [_RELAY_AGENT]
    unknown = canonical_json({"agent": "0190a000-0000-7000-8000-0000000004ff"})
    status, _, _ = await handlers["POST", "/host-local/questions"](unknown)
    assert status == 404


# meiva:note
# An agent this node knows but whose placement lives on another node is never served from the local
# copy: with no relay to forward to, the answer is "not hosted on this node", not a local read.
async def test_an_agent_placed_elsewhere_is_not_served_locally(tmp_path: Path) -> None:
    writes_a = _build_node(tmp_path / "node-a", "air", host_node="mini")
    routes_a = LocalRoutes(
        writes_a,
        _NoDelivery(),
        {_RELAY_AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal(f"user:{writes_a.node.cluster_id}"),
        projection=ProjectionReader(writes_a, now=lambda: _NOW),
        questions=HostQuestions(writes_a, lambda: _NOW),
    )
    handlers = local_user_routes(routes_a, None, None)
    body = canonical_json({"agent": str(_RELAY_AGENT)})
    status, raw, _ = await handlers["POST", "/host-local/questions"](body)
    assert (status, _JSON_OBJ.validate_json(raw)) == (
        404,
        {"error": "agent is not hosted on this node"},
    )


def _command_names(response: tuple[int, bytes, str]) -> set[str]:
    status, raw, _ = response
    assert status == 200
    return _command_names_body(raw)


def _command_names_body(raw: bytes) -> set[str]:
    return {row.name for row in CommandsResponse.model_validate_json(raw).commands}


async def test_cross_node_browser_http_commands_relay_and_fallback(tmp_path: Path) -> None:
    local_home = tmp_path / "home-air"
    remote_home = tmp_path / "home-mini"
    (local_home / "commands").mkdir(parents=True, exist_ok=True)
    _ = (local_home / "commands" / "local-only.md").write_text("Local body", encoding="utf-8")
    (remote_home / "commands").mkdir(parents=True, exist_ok=True)
    _ = (remote_home / "commands" / "remote-only.md").write_text("Remote body", encoding="utf-8")

    def _no_skills(_home: Path, _environ: object) -> tuple[()]:
        return ()

    writes_b = _build_node(tmp_path / "node-b", "mini", host_node="mini")
    routes_b = LocalRoutes(
        writes_b,
        _NoDelivery(),
        {_RELAY_AGENT: Harness.CODEX},
        OriginPrincipal(f"user:{writes_b.node.cluster_id}"),
        projection=ProjectionReader(writes_b, now=lambda: _NOW),
        commands=HostCommands(home=remote_home, environ={}, load_skills=_no_skills),  # type: ignore[arg-type]
    )
    activity_b = UserActivity(
        writes_b,
        {_RELAY_AGENT: Harness.CODEX},
        None,
        _no_schedules,
        {},
        {},
        lambda _: 0,
        running_turn_id=lambda _agent: None,
    )
    relay_b = UserRelay(
        writes_b,
        routes_b.apply_user,
        lambda: (_RELAY_AGENT,),
        None,
        lambda: _NOW,
        activity_b.read,
        activity_b.children,
    )

    writes_a = _build_node(tmp_path / "node-a", "air", host_node="mini")
    reachable = [True]

    async def peer_handler(request: httpx.Request) -> httpx.Response:
        if not reachable[0]:
            raise httpx.ConnectError("peer offline")
        status, body, content_type = await _serve_peer(relay_b, request)
        return httpx.Response(
            status, stream=httpx.ByteStream(body), headers={"Content-Type": content_type}
        )

    async with AsyncExitStack() as stack:
        peer_client = await stack.enter_async_context(
            httpx.AsyncClient(transport=httpx.MockTransport(peer_handler))
        )
        exchange_a = AgentMessagePeerExchange(
            peer_client, lambda _node: httpx.URL("https://mini.local")
        )
        routes_a = LocalRoutes(
            writes_a,
            _NoDelivery(),
            {},
            OriginPrincipal(f"user:{writes_a.node.cluster_id}"),
            projection=ProjectionReader(writes_a, now=lambda: _NOW),
            commands=HostCommands(home=local_home, environ={}, load_skills=_no_skills),  # type: ignore[arg-type]
        )
        activity_a = UserActivity(
            writes_a,
            {},
            None,
            _no_schedules,
            {},
            {},
            lambda _: 0,
            running_turn_id=lambda _agent: None,
        )
        relay_a = UserRelay(
            writes_a,
            routes_a.apply_user,
            tuple,
            exchange_a,
            lambda: _NOW,
            activity_a.read,
            activity_a.children,
            peer_nodes=frozenset({"mini"}),
            directory=PeerDirectory(exchange_a, "air", frozenset({"mini"}), retry_after_s=0),
        )
        token = "t" * 40
        host_routes_a = local_user_routes(routes_a, None, relay_a)
        app = create_browser_app(
            local_route_caller(host_routes_a),
            gateway_token_digest=hashlib.sha256(token.encode("ascii")).hexdigest(),
            monotonic=lambda: 100.0,
            wall_clock=_NOW.timestamp,
            mint_session=lambda: "s" * 40,
        )
        http = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:8280",
                headers={"Authorization": f"Bearer {token}"},
            )
        )
        unscoped = await http.get("/api/commands")
        assert unscoped.status_code == 200
        assert {"compact", "local-only"} <= _command_names_body(unscoped.content)

        relayed = await http.get(f"/api/agents/{_RELAY_AGENT}/commands")
        assert relayed.status_code == 200
        relayed_names = _command_names_body(relayed.content)
        assert "remote-only" in relayed_names
        assert "local-only" not in relayed_names
        assert "compact" in relayed_names
        direct_relayed_names = _command_names(
            await host_routes_a["POST", "/host-local/commands"](
                canonical_json({"agent": str(_RELAY_AGENT)})
            )
        )
        assert "remote-only" in direct_relayed_names
        assert "local-only" not in direct_relayed_names

        reachable[0] = False
        fallback = await http.get(f"/api/agents/{_RELAY_AGENT}/commands")
        assert fallback.status_code == 200
        fallback_names = _command_names_body(fallback.content)
        assert "local-only" in fallback_names
        assert "compact" in fallback_names
        direct_fallback_names = _command_names(
            await host_routes_a["POST", "/host-local/commands"](
                canonical_json({"agent": str(_RELAY_AGENT)})
            )
        )
        assert "local-only" in direct_fallback_names
        assert "compact" in direct_fallback_names


async def test_live_roster_marks_cluster_activity_capability(tmp_path: Path) -> None:
    async with _relay_http(tmp_path) as http:
        r_roster = await http.get("/api/chat/live/agents")
        assert r_roster.status_code == 200
        roster_payload = _JSON_OBJ.validate_json(r_roster.content)
        rows = TypeAdapter(list[dict[str, object]]).validate_python(roster_payload["agents"])
        assert len(rows) == 1
        agent = LiveUserAgent.model_validate_json(canonical_json(rows[0]))
        assert agent.capabilities.activity is True


async def test_live_roster_carries_the_agent_context_meter(tmp_path: Path) -> None:
    async with _relay_http(
        tmp_path,
        context_usage=lambda _agent: ContextUsage(used_tokens=321, window_tokens=1000),
    ) as http:
        response = await http.get("/api/chat/live/agents")
    assert response.status_code == 200
    payload = _JSON_OBJ.validate_json(response.content)
    rows = TypeAdapter(list[dict[str, object]]).validate_python(payload["agents"])
    assert rows[0]["context_usage"] == {"used_tokens": 321, "window_tokens": 1000}


async def test_user_compact_command_is_queued_for_an_external_agent(tmp_path: Path) -> None:
    writes = _build_node(tmp_path / "node", "mini", host_node="mini")
    delivery = _NoDelivery()
    routes = LocalRoutes(
        writes,
        delivery,
        {_RELAY_AGENT: Harness.CODEX},
        OriginPrincipal(f"user:{writes.node.cluster_id}"),
        projection=ProjectionReader(writes, now=lambda: _NOW),
    )
    submission = UserSubmit(
        agent=_RELAY_AGENT, operation_key="compact", content="/compact", delivery=None
    )
    status, raw, _ = await routes.submit(submission.model_dump_json().encode())
    assert status == 202
    receipt = _JSON_OBJ.validate_json(raw)
    assert receipt["kind"] == "compact_queued"
    assert delivery.compactions == [(_RELAY_AGENT, receipt["operation_key"])]
    with writes.local_turn_transaction(_RELAY_AGENT, write=False) as (conn, _):
        assert conn.execute("SELECT count(*) FROM host_inbox").fetchone() == (0,)


async def test_attached_activity_omits_stop_and_attachment_controls(tmp_path: Path) -> None:
    routes, relay = _build_remote_host_relay(tmp_path, harness=Harness.ANTIGRAVITY)
    schema = Path(__file__).resolve().parents[7] / "db" / "schema.sql"
    with routes.writes.local_turn_transaction(_RELAY_AGENT, write=True) as (conn, _):
        for ddl in schema.read_text(encoding="utf-8").split(";"):
            if ddl.strip():
                _ = conn.execute(ddl)
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            ("a" * 32, b"b" * 32, "fixture-cascade", "/fixture/transcript_full.jsonl"),
        )
    status, body, _ = await relay.live_roster(b"{}")
    assert status == 200
    (row,) = TypeAdapter(list[LiveUserAgent]).validate_python(
        _JSON_OBJ.validate_json(body)["agents"], strict=False
    )
    assert (row.agent, row.harness) == (_RELAY_AGENT, Harness.ANTIGRAVITY)
    assert row.capabilities.submit and not row.capabilities.stop
    assert row.capabilities.attachments is None
