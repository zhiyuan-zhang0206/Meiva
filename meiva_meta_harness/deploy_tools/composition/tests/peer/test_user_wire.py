import hashlib
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Never
from uuid import UUID

from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import HostLocalAPI
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.scope import local_host_scope
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy
from meiva_meta_harness.domain.to_user.host_workspace import HostWorkspaceRead

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter, ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.ask import AskBatch, AskQuestion
from base.api_contracts.conversation.live_chat import LiveUserAgent
from base.api_contracts.conversation.user_delivery import AgentStepsSnapshot, StepItemIn
from base.api_contracts.harness.values import QuestionType, TextQuestion
from base.api_contracts.host.agent_roster import RosterAgent
from base.daemon.health import RouteHandler
from base.lm.harness import ContextUsage
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from meiva_meta_harness.agent_host.invocation.external.host_commands import HostCommands
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_host,
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    UserSubmit,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.usage_ledger import (
    HostUsageLedgerService,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import (
    LocalRoutes,
    local_user_routes,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_activity import (
    UserActivity,
)
from meiva_meta_harness.agent_host.invocation.provider.usage_record import price_usage_row
from meiva_meta_harness.agent_host.invocation.settlement.usage_rows import upsert_usage_rows
from meiva_meta_harness.browser_http.app import create_browser_app
from meiva_meta_harness.browser_http.contracts.commands import CommandsResponse
from meiva_meta_harness.browser_http.server import local_route_caller
from meiva_meta_harness.domain.inbox.host_write import OperationKey, OriginPrincipal
from meiva_meta_harness.domain.peer_contract.legacy_aliases import LegacyAgentAliases
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.domain.peer_contract.trust import canonical_json
from meiva_meta_harness.domain.to_user.steps.host_store import write_agent_steps
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.user.directory import PeerDirectory
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.fleet.user.user_wire import (
    USER_DIRECTORY_PATH,
    USER_PEER_PATH,
    USER_ROSTER_PATH,
    PeerDirectoryRequest,
)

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
    has_workspace: Callable[[UUID], bool] | None = None,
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
        lambda _agent: None,
        _no_schedules,
        {},
        {},
        lambda _: 0,
        context_usage=context_usage,
        running_turn_id=lambda _agent: None,
        has_workspace=has_workspace,
    )
    return routes_b, UserRelay(
        HostLocalAPI(
            writes=writes_b,
            apply=routes_b.apply_user,
            local_agents=lambda: (_RELAY_AGENT,),
            activity=activity_b.read,
            local_children=activity_b.children,
            agent_rows=routes_b.read_agent_rows,
        ),
        exchange=None,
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
    }
    return await handlers[request.url.path](request.content)


@asynccontextmanager
async def _relay_http(
    tmp_path: Path,
    *,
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
        if request.url.host == "ghost":
            raise httpx.ConnectError("peer offline")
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
        exchange = AgentMessagePeerExchange(client, lambda node: httpx.URL(f"https://{node}"))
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
            lambda _agent: None,
            _no_schedules,
            {},
            {},
            lambda _: 0,
            context_usage=context_usage,
            running_turn_id=lambda _agent: None,
        )
        directory = PeerDirectory(exchange, "air", peers)
        relay_a = UserRelay(
            HostLocalAPI(
                writes=writes_a,
                apply=routes_a.apply_user,
                local_agents=tuple,
                activity=activity_a.read,
                local_children=activity_a.children,
            ),
            exchange=exchange,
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


async def test_refused_directory_is_reported_as_unavailable(tmp_path: Path) -> None:
    async with _relay_http(tmp_path, receiver_hosts=frozenset({"mini"})) as http:
        response = await http.get(f"/api/agents/{_RELAY_AGENT}/activity")
    assert response.status_code == 503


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
async def test_cross_node_questions_are_relayed_to_the_owning_node(tmp_path: Path) -> None:
    async with _relay_http(tmp_path) as http:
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
            _JSON_OBJ.validate_json(timeline.content)["items"]
        )
        (reply,) = entries
        assert reply["kind"] == "system_note"
        assert reply["note_type"] == "question_answer"
        assert reply["payload"] == 'Re: question #1 "Ship it?"\n\nAnswer: yes'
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
# peer that does not answer for itself is named in `unavailable_hosts`, never silently left out.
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
    assert roster["unavailable_hosts"] == ["ghost"]


async def test_live_roster_marks_a_peer_with_an_invalid_snapshot_unavailable(
    tmp_path: Path,
) -> None:
    async with _relay_http(
        tmp_path, legacy_live_roster=b'{"agents":[{"agent":"invalid"}]}'
    ) as http:
        response = await http.get("/api/chat/live/agents")
    assert response.status_code == 200
    assert _JSON_OBJ.validate_json(response.content) == {
        "agents": [],
        "unavailable_hosts": ["mini"],
    }


async def test_a_peer_that_cannot_list_its_agents_returns_unavailable(
    tmp_path: Path,
) -> None:
    _, relay_b = _build_remote_host_relay(tmp_path)

    async def bad_roster() -> tuple[RosterAgent, ...]:
        raise ValueError("roster snapshot failed")

    broken = replace(relay_b, local=replace(relay_b.local, agent_rows=bad_roster))
    request = PeerDirectoryRequest(ingress="air").wire()
    status, body, _ = await broken.receive_directory(request)
    assert status == 503
    assert "unavailable" in body.decode()


async def test_peer_inventory_refuses_the_whole_malformed_host_snapshot(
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
        assert request.url.path == USER_DIRECTORY_PATH
        reply = canonical_json(
            {"node": node, "agents": [first, {**first, "display_to_user": "no"}, second]}
        )
        return httpx.Response(200, stream=httpx.ByteStream(reply))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        exchange = AgentMessagePeerExchange(client, lambda target: httpx.URL(f"http://{target}"))
        peers, failed = await replace(
            relay, peer_nodes=frozenset({node}), exchange=exchange
        ).peer_agent_rows()
    assert peers == {}
    assert failed == {"air"}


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
        lambda _agent: None,
        _no_schedules,
        {},
        {},
        lambda _: 0,
        running_turn_id=lambda _agent: None,
    )
    relay_b = UserRelay(
        HostLocalAPI(
            writes=writes_b,
            apply=routes_b.apply_user,
            local_agents=lambda: (_RELAY_AGENT,),
            activity=activity_b.read,
            local_children=activity_b.children,
            agent_rows=routes_b.read_agent_rows,
        ),
        exchange=None,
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
            lambda _agent: None,
            _no_schedules,
            {},
            {},
            lambda _: 0,
            running_turn_id=lambda _agent: None,
        )
        relay_a = UserRelay(
            HostLocalAPI(
                writes=writes_a,
                apply=routes_a.apply_user,
                local_agents=tuple,
                activity=activity_a.read,
                local_children=activity_a.children,
            ),
            exchange=exchange_a,
            peer_nodes=frozenset({"mini"}),
            directory=PeerDirectory(exchange_a, "air", frozenset({"mini"})),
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


@pytest.mark.parametrize(
    ("table", "has_ws", "expected_attachments", "expected_workspace_files"),
    [
        ("host_bridge_home", True, True, True),
        ("host_bridge_home", False, True, None),
        ("host_record_free_client", True, None, None),
    ],
    ids=["bridge-home-with-workspace", "bridge-home-without-workspace", "record-free-home"],
)
async def test_client_owned_activity_capabilities(
    tmp_path: Path,
    table: str,
    has_ws: bool,
    expected_attachments: bool | None,
    expected_workspace_files: bool | None,
) -> None:
    routes, relay = _build_remote_host_relay(
        tmp_path,
        harness=Harness.ANTIGRAVITY,
        has_workspace=lambda _agent: has_ws,
    )
    with routes.writes.local_turn_transaction(_RELAY_AGENT, write=True) as (conn, _):
        sql = (
            "INSERT INTO host_bridge_home VALUES (1)"
            if table == "host_bridge_home"
            else "INSERT INTO host_record_free_client VALUES (1)"
        )
        _ = conn.execute(sql)
    status, body, _ = await relay.live_roster(b"{}")
    assert status == 200
    (row,) = TypeAdapter(list[LiveUserAgent]).validate_python(
        _JSON_OBJ.validate_json(body)["agents"], strict=False
    )
    assert (row.agent, row.harness) == (_RELAY_AGENT, Harness.ANTIGRAVITY)
    assert row.capabilities.submit and not row.capabilities.stop
    assert row.capabilities.attachments is expected_attachments
    assert row.capabilities.workspace_files is expected_workspace_files


async def test_bridge_home_workspace_routes_serve_document_list_and_content(tmp_path: Path) -> None:
    writes = _build_node(tmp_path / "node-b", "mini", host_node="mini")
    workspace = tmp_path.resolve() / "bridge-ws"
    workspace.mkdir(mode=0o700)
    _ = (workspace / "to_user.md").write_text("# Shared Context\nhello bridge\n")
    _ = (workspace / "notes.txt").write_text("bridge workspace note")
    with writes.local_turn_transaction(_RELAY_AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    routes = LocalRoutes(
        writes,
        _NoDelivery(),
        {_RELAY_AGENT: Harness.ANTIGRAVITY},
        OriginPrincipal(f"user:{writes.node.cluster_id}"),
        projection=ProjectionReader(writes, now=lambda: _NOW),
        workspaces={_RELAY_AGENT: workspace},
        linked_files=LinkedFilePolicy(tmp_path.resolve(), darwin=False),
    )
    scope = local_host_scope("mini")
    doc_status, doc_body, _ = await routes.apply_user(
        "workspace_document",
        _RELAY_AGENT,
        f'{{"agent":"{_RELAY_AGENT}","kind":"to-user"}}'.encode(),
        scope,
    )
    assert doc_status == 200
    assert "hello bridge" in str(_JSON_OBJ.validate_json(doc_body)["content"])
    list_status, list_body, _ = await routes.apply_user(
        "workspace_files",
        _RELAY_AGENT,
        HostWorkspaceRead(agent=_RELAY_AGENT, mode="list").model_dump_json().encode(),
        scope,
    )
    assert list_status == 200
    entries = TypeAdapter(list[dict[str, object]]).validate_python(
        _JSON_OBJ.validate_json(list_body)["entries"]
    )
    assert {str(entry["name"]) for entry in entries} == {"notes.txt", "to_user.md"}
    read_status, read_body, _ = await routes.apply_user(
        "workspace_files",
        _RELAY_AGENT,
        HostWorkspaceRead(agent=_RELAY_AGENT, mode="content", path="notes.txt")
        .model_dump_json()
        .encode(),
        scope,
    )
    assert read_status == 200
    assert _JSON_OBJ.validate_json(read_body)["content"] == "bridge workspace note"
