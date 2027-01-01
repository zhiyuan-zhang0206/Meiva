import asyncio
import json
import os
import stat
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from pydantic import BaseModel, TypeAdapter

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline.timeline_v4 import (
    TimelineItemKind,
    TimelineItemV4,
    TimelinePageV4,
)
from base.api_contracts.host.agents.agent_roster import AgentRoster, RosterPendingRuntime
from base.api_contracts.host.transport.status import (
    SubscriptionBalance,
    SubscriptionWindow,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.execution.idempotency import USER_SEND_OPERATION_PREFIX
from base.clock import SYSTEM_TIMERS, Deadline
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.paths import agent_workspace_path
from mmhr.agent_host.invocation.host_runtime.config import read_config
from mmhr.agent_host.invocation.host_runtime.interactions.activity import (
    prepare_host_balances,
)
from mmhr.agent_host.invocation.host_runtime.tests.host_fixture import submit_chat
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import set_runner
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    result_turn_key,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    write_projected_turn,
)
from mmhr.deploy_tools.composition.tests.host.birth_fixture import (
    birth_fixture,
    birth_writer,
    write_host_config,
)
from mmhr.deploy_tools.composition.tests.host.boot_fixture import signed_in_codex
from mmhr.deploy_tools.composition.tests.watched_host import (
    assert_opened_off_the_loop,
    watched_host,
)
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.peer_contract.tests.ids import OTHER_AGENT
from mmhr.domain.timeline.visibility import evaluate_assistant_visibility
from mmhr.host.host_bootstrap import meiva_token_file
from mmhr.storage.schemas.runtime_overrides import RUNTIME_OVERRIDES_DB

_TOKEN = "fixture-only-local-token-aaaaaaaaaaaaaaaa"  # noqa: S105
_RUNTIME = "/host-local/agents/runtime"
_HOST_LOG_LINE = TypeAdapter(dict[str, str | int | None])
# How long a test waits for the Host or a CLI before it counts as stuck.
_WAIT_S = 60.0


async def _wait_found[T](look: Callable[[], Awaitable[T | None]], message: str) -> T:
    """What `look` finds, once it is not None; fails with `message` after `_WAIT_S`."""
    deadline = Deadline.after(SYSTEM_TIMERS, _WAIT_S)
    while True:
        over = deadline.left() is None
        found = await look()
        if found is not None:
            return found
        if over:
            pytest.fail(message)
        await asyncio.sleep(0.05)


@asynccontextmanager
async def _host(home: Path, config: Path, port: int) -> AsyncGenerator[httpx.AsyncClient]:
    with (home / "host.log").open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            *watched_host(home),
            "--config",
            str(config),
            stdout=log,
            stderr=asyncio.subprocess.STDOUT,
            env={"HOME": str(home), "MEIVA_HOME": str(home), "PATH": os.defpath},
        )
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", timeout=10, trust_env=False
            ) as client:

                async def health() -> int | None:
                    assert process.returncode is None
                    try:
                        return (await client.get("/healthz")).status_code
                    except httpx.RequestError:
                        return None

                assert await _wait_found(health, "Host listener is unavailable") == 200
                yield client
        except BaseException as error:
            error.add_note((home / "host.log").read_text(errors="replace")[-8000:])
            if (host_log := home / "logs" / "host.jsonl").is_file():
                error.add_note(host_log.read_text(errors="replace")[-8000:])
            raise
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    _ = await asyncio.wait_for(process.wait(), 15)
                except TimeoutError:
                    process.kill()
                    _ = await process.wait()
                    raise
    assert_opened_off_the_loop(home)


async def _assert_roster(
    client: httpx.AsyncClient,
    harness: Harness,
    model: str,
    effort: str | None,
) -> None:
    reply = await client.post("/host-local/roster", json={})
    assert reply.status_code == 200, reply.text
    assert reply.json()["agents"][0]["harness"] == harness.value
    assert reply.json()["agents"][0]["host_model"] == {"model": model, "reasoning_effort": effort}


async def test_host_runtime_changes_live_and_survives_restart(
    tmp_path: Path,
    unused_tcp_port: int,
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    config = raw.model_copy(
        update={
            "agents": [entry.model_copy(update={"model": "claude-fixture"})],
            "port": unused_tcp_port,
            "codex": signed_in_codex(tmp_path),
        }
    )
    write_host_config(request, config)
    original = request.config.read_text()
    agent = str(entry.agent)

    async with _host(request.home, request.config, config.port) as client:
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": None})
        assert reply.status_code == 401
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _assert_roster(client, Harness.CLAUDE_CODE, "claude-fixture", None)
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {"harness": "antigravity", "model": "gemini-4-neon"},
            },
        )
        assert reply.status_code == 400
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {
                    "harness": "codex",
                    "model": "gpt-6.3-astra",
                    "reasoning_effort": "xhigh",
                },
            },
        )
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CODEX, "gpt-6.3-astra", "xhigh")
        handoff = _inbox_entries(await _read_timeline(client, agent))
        assert [(row.kind, row.source) for row in handoff] == [
            (TimelineItemKind.SYSTEM_NOTE, InboxKind.HARNESS_HANDOFF.value)
        ]
        assert "Harness switched from claude_code to codex" in handoff[0].payload
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {"model": "gpt-6.2-sol", "reasoning_effort": "low"},
            },
        )
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CODEX, "gpt-6.2-sol", "low")

    database = request.home / "state" / "runtime-overrides.sqlite3"
    assert stat.S_IMODE(database.stat().st_mode) == 0o600
    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _assert_roster(client, Harness.CODEX, "gpt-6.2-sol", "low")
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": None})
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CLAUDE_CODE, "claude-fixture", None)
    assert request.config.read_text() == original
    _assert_two_starts_logged_to_the_host_log(request.home)


async def test_configure_refuses_what_the_harness_does_not_offer(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    retired = {"harness": Harness.CODEX, "model": "gpt-5.5", "reasoning_effort": "low"}
    config = raw.model_copy(
        update={
            "agents": [entry.model_copy(update=retired)],
            "port": unused_tcp_port,
            "codex": signed_in_codex(tmp_path),
        }
    )
    write_host_config(request, config)
    not_offered = (
        "codex on machine mini does not offer model '{}'. Available: gpt-6.3-astra, gpt-6.2-sol."
    )

    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"

        async def refusal(**override: str) -> str:
            reply = await client.post(
                _RUNTIME, json={"agent": str(entry.agent), "override": override}
            )
            assert reply.status_code == 400, reply.text
            await _assert_roster(client, Harness.CODEX, "gpt-5.5", "low")
            body = object_of(reply.json)
            assert is_object_dict(body) and isinstance(body["error"], str)
            return body["error"]

        assert await refusal(model="gpt-typo") == not_offered.format("gpt-typo")
        assert await refusal(model="gpt-6.2-sol", reasoning_effort="xhigh") == (
            "Model gpt-6.2-sol on codex does not support reasoning effort 'xhigh'. "
            "Available: low, high."
        )
        # /usr/bin/false reports no login, so the Claude Code list cannot be read.
        assert await refusal(harness="claude_code", model="claude-opus-5-6") == (
            "claude_code cannot run on machine mini: claude auth status printed no JSON."
        )
        # Only the effort changes, but the Agent's own model is no longer offered.
        assert await refusal(model="gpt-5.5", reasoning_effort="high") == (
            not_offered.format("gpt-5.5")
            + " The Agent already runs on gpt-5.5 and can keep it, but any change to its settings, "
            "reasoning effort included, is checked against this list."
        )
        override = {"model": "gpt-6.2-sol", "reasoning_effort": "high"}
        reply = await client.post(_RUNTIME, json={"agent": str(entry.agent), "override": override})
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.CODEX, "gpt-6.2-sol", "high")


async def test_host_restarts_after_the_first_turn_on_a_new_harness_was_interrupted(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    config = raw.model_copy(update={"port": unused_tcp_port, "codex": signed_in_codex(tmp_path)})
    write_host_config(request, config)
    agent = str(entry.agent)
    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        pin = {"harness": "codex", "model": "gpt-6.2-sol"}
        reply = await client.post(_RUNTIME, json={"agent": agent, "override": pin})
        assert reply.status_code == 200, reply.text

    now = system_clock().now()
    completed = ProjectedTurnResult(
        harness="claude_code", session_id="claude-session", provider_turn_id="claude-turn"
    )
    interrupted = ProjectedTurnResult(
        harness="codex", session_id="codex-session", provider_turn_id="codex-turn"
    )
    writes = birth_writer(request)
    inputs = {
        result_turn_key(result): submit_chat(writes, result.provider_turn_id)
        for result in (completed, interrupted)
    }
    with writes.local_turn_transaction(entry.agent, write=True) as (conn, _):
        for turn in (
            ProjectedTurn(
                result_turn_key(completed),
                ProjectedTurnStatus.COMPLETED,
                completed,
                ended_at=now.isoformat(),
            ),
            ProjectedTurn(
                result_turn_key(interrupted),
                ProjectedTurnStatus.INTERRUPTED,
                interrupted,
                failure_reason=ProjectedTurnFailure.INTERRUPTED,
                ended_at=(now + timedelta(minutes=1)).isoformat(),
            ),
        ):
            _ = write_projected_turn(conn, turn, inbox_ids=(inputs[turn.turn_key],))

    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        assert await _read_roster(client) == {agent: Harness.CODEX}


def _assert_two_starts_logged_to_the_host_log(home: Path) -> None:
    lines = [
        _HOST_LOG_LINE.validate_json(line)
        for line in (home / "logs" / "host.jsonl").read_text().splitlines()
    ]
    starts = [line for line in lines if str(line["msg"]).startswith("Agent Host starting")]
    assert len(starts) == 2
    assert len({line["boot_id"] for line in starts}) == 2
    assert {line["home"] for line in lines} == {str(home.resolve())}
    assert len({line["boot_id"] for line in lines}) == 2
    assert "Agent Host starting" not in (home / "host.log").read_text(errors="replace")


async def _wait_for_launch(marker: Path, text: str = "") -> str:
    async def look() -> str | None:
        if marker.is_file() and (args := marker.read_text()) and text in args:
            return args
        return None

    return await _wait_found(look, "Provider did not launch")


class _Configured(BaseModel):
    pending_runtime: RosterPendingRuntime | None


async def _waiting(client: httpx.AsyncClient) -> RosterPendingRuntime | None:
    response = await client.post("/host-local/roster", json={})
    (row,) = AgentRoster.model_validate_json(response.content).agents
    return row.pending_runtime


async def _configure(
    client: httpx.AsyncClient, agent: str, override: dict[str, str]
) -> RosterPendingRuntime | None:
    """The settings that wait for the end of the turn, as the reply and the roster say them."""
    reply = await client.post(_RUNTIME, json={"agent": agent, "override": override})
    assert reply.status_code == 200, reply.text
    waiting = _Configured.model_validate_json(reply.content).pending_runtime
    assert await _waiting(client) == waiting
    return waiting


@pytest.mark.parametrize("host_restarts", [False, True])
async def test_a_change_during_an_actual_turn_applies_to_the_next_one(
    tmp_path: Path, unused_tcp_port: int, host_restarts: bool
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    executable = tmp_path / "claude"
    _ = executable.write_text(
        f"#!{sys.executable}\n"
        + """import json
import sys
import time
from pathlib import Path

if sys.argv[1] in ("-v", "--version"):
    print("2.1.322 (Claude Code)")
    sys.exit(0)
if sys.argv[1] == "auth":
    print(json.dumps({"loggedIn": True}))
    sys.exit(0)
if "--no-session-persistence" in sys.argv:  # the model probe runs in the pytest cwd
    models = [
        {"value": "claude-hot-override", "supportedEffortLevels": ["high"]},
        {"value": "claude-next", "supportedEffortLevels": ["low", "high"]},
    ]
    print(json.dumps({"type": "control_response", "response": {"response": {"models": models}}}))
    sys.exit(0)

Path("provider-args").write_text("\\n".join(sys.argv[1:]))
for line in sys.stdin:
    frame = json.loads(line)
    if frame["type"] == "user":
        Path("provider-input.tmp").write_text(line)
        Path("provider-input.tmp").replace("provider-input")
        break
    print(
        json.dumps({
            "type": "control_response",
            "response": {
                "subtype": "success", "request_id": frame["request_id"], "response": {},
            },
        }),
        flush=True,
    )

while not Path("release-provider").exists():
    time.sleep(0.05)
"""
    )
    executable.chmod(0o700)
    config = raw.model_copy(
        update={
            "port": unused_tcp_port,
            "claude": executable,
            "codex": raw.claude,
            "agents": [entry.model_copy(update={"harness": Harness.CODEX})],
        }
    )
    write_host_config(request, config)
    agent = str(entry.agent)

    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        pin = {"harness": "claude_code", "model": "claude-hot-override", "reasoning_effort": "high"}
        letter = (" \nGoal: " + '"' * 36 + "\u72b6\u6001\u5df2\u786e\u8ba4\u3002\r\n") * 900
        assert len(json.dumps(letter).encode()) > 64 * 1024
        reply = await client.post(
            _RUNTIME, json={"agent": agent, "override": pin, "message": letter}
        )
        assert reply.status_code == 200, reply.text
        try:
            args = await _wait_for_launch(
                agent_workspace_path(request.home, entry.agent) / "provider-args"
            )
            assert "claude-hot-override" in args
            raw_input = await _wait_for_launch(
                agent_workspace_path(request.home, entry.agent) / "provider-input"
            )
            assert json.dumps(letter)[1:-1] in raw_input
            assert "Harness handoff from MMHR" in raw_input
            database = request.home / "state" / "runtime-overrides.sqlite3"
            with RUNTIME_OVERRIDES_DB.read(database, timeout_s=3) as conn:
                assert conn.execute(
                    "SELECT count(*) FROM host_runtime_overrides WHERE pin LIKE '%Goal: %'"
                ).fetchone() == (0,)
            unknown = {"agent": agent, "override": {"model": "claude-midturn"}}
            assert (await client.post(_RUNTIME, json=unknown)).status_code == 400
            for effort in ("high", "low"):
                override = {"model": "claude-next", "reasoning_effort": effort}
                waiting = await _configure(client, agent, override)
                assert waiting == RosterPendingRuntime(
                    harness=Harness.CLAUDE_CODE, model="claude-next", reasoning_effort=effort
                )
            await _assert_roster(client, Harness.CLAUDE_CODE, "claude-hot-override", "high")
            assert (
                agent_workspace_path(request.home, entry.agent) / "provider-args"
            ).read_text() == args
            if not host_restarts:
                (agent_workspace_path(request.home, entry.agent) / "release-provider").touch()
                await _assert_next_turn_runs_on_the_change(
                    client, agent, agent_workspace_path(request.home, entry.agent)
                )
        finally:
            (agent_workspace_path(request.home, entry.agent) / "release-provider").touch()
    if host_restarts:
        async with _host(request.home, request.config, config.port) as client:
            client.headers["Authorization"] = f"Bearer {_TOKEN}"
            await _assert_next_turn_runs_on_the_change(
                client, agent, agent_workspace_path(request.home, entry.agent)
            )


async def _assert_next_turn_runs_on_the_change(
    client: httpx.AsyncClient, agent: str, workspace: Path
) -> None:
    await _send_chat(client, agent, "the next turn")
    args = (await _wait_for_launch(workspace / "provider-args", "claude-next")).splitlines()
    assert args[args.index("--effort") + 1] == "low"
    await _assert_roster(client, Harness.CLAUDE_CODE, "claude-next", "low")
    assert await _waiting(client) is None


def _write_subscription_window(home: Path, account: str, remaining: float, reset: datetime) -> None:
    now = system_clock().now()
    reading = SubscriptionBalance(
        node="mini",
        provider="claude",
        account=account,
        observed_at=now,
        expires_at=now + timedelta(minutes=30),
        windows=(
            SubscriptionWindow(
                name="session",
                remaining_percent=remaining,
                resets_at=reset,
            ),
        ),
    )
    balances = prepare_host_balances(home, "mini", darwin=False)
    assert balances.persist_balance(reading)


def _fixture_claude(tmp_path: Path) -> Path:
    executable = tmp_path / "claude"
    _ = executable.write_text(
        f"#!{sys.executable}\n"
        + """import json
import sys
from pathlib import Path

from mmhr.agent_host.invocation.provider.tests.host_claude_cli import main

if sys.argv[1] == "auth":
    print(json.dumps({"loggedIn": True}))
elif "--no-session-persistence" in sys.argv:
    models = [
        {"value": model, "supportedEffortLevels": ["low", "high"]}
        for model in ("claude-fixture", "claude-next")
    ]
    print(json.dumps({"type": "control_response", "response": {"response": {"models": models}}}))
else:
    if sys.argv[1] != "-v":
        Path("claude-launch-args").write_text(json.dumps(sys.argv[1:]))
    main()
"""
    )
    executable.chmod(0o700)
    return executable


def _fixture_agy(tmp_path: Path) -> Path:
    executable = tmp_path / "agy"
    _ = executable.write_text(
        f"#!{sys.executable}\n"
        """import sys
from mmhr.agent_host.invocation.provider.tests.host_agy_cli import main

if sys.argv[1:] == ["models"]:
    print("gemini-3.1-pro-high  Gemini Pro fixture")
    print("gemini-3-flash-high  Gemini Flash fixture")
else:
    main()
"""
    )
    executable.chmod(0o700)
    return executable


async def test_sdk_restart_delivers_handoff_without_another_user_input(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    config = raw.model_copy(
        update={
            "claude": _fixture_claude(tmp_path),
            "antigravity": _fixture_agy(tmp_path),
            "enable_sdk": True,
            "port": unused_tcp_port,
        }
    )
    write_host_config(request, config)
    agent = str(entry.agent)
    prompt = "fixture self restart"
    handoff_text = (
        "Harness switched from claude_code to antigravity because "
        "the Agent requested a switch at turn end.\n\nFixture letter for the next harness."
    )

    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _send_chat(client, agent, prompt)
        try:
            queued = await _wait_for_launch(
                agent_workspace_path(request.home, entry.agent) / "restart-queued"
            )
            assert "Runtime switch queued" in queued
            assert await _read_roster(client) == {agent: Harness.CLAUDE_CODE}
            waiting = await _waiting(client)
            assert waiting is not None and waiting.harness is Harness.ANTIGRAVITY
        finally:
            (agent_workspace_path(request.home, entry.agent) / "release-restart").touch()

        _ = await _await_entry(client, agent, prompt, "completed")
        _ = await _await_replies(client, agent, lambda replies: queued in replies)
        successor = await _await_entry(client, agent, handoff_text, "completed")
        assert (
            successor.source == InboxKind.HARNESS_HANDOFF.value
            or successor.note_type == "platform_notice"
        )
        assert await _read_roster(client) == {agent: Harness.ANTIGRAVITY}
        (transcript,) = (request.home / ".gemini/antigravity-cli/brain").glob(
            "*/.system_generated/logs/transcript_full.jsonl"
        )
        given = transcript.read_text().splitlines()[0]
        assert given.count("Fixture letter for the next harness.") == 1


@pytest.mark.parametrize(
    ("self_restart", "model", "effort"),
    [
        (True, "claude-next", "high"),
        (True, "claude-fixture", "low"),
        (False, "claude-next", "high"),
    ],
)
async def test_same_harness_switch_wakes_and_resumes_the_native_session(
    tmp_path: Path, unused_tcp_port: int, self_restart: bool, model: str, effort: str
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    config = raw.model_copy(
        update={
            "claude": _fixture_claude(tmp_path),
            "agents": [
                entry.model_copy(update={"model": "claude-fixture", "reasoning_effort": "high"})
            ],
            "enable_sdk": True,
            "port": unused_tcp_port,
        }
    )
    write_host_config(request, config)
    agent = str(entry.agent)
    workspace = agent_workspace_path(request.home, entry.agent)
    (prompt, letter) = (
        (
            f"fixture self restart claude_code {model} {effort}",
            "Fixture letter for the next harness.",
        )
        if self_restart
        else ("first turn before configure", "Continue on the new model.")
    )

    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _send_chat(client, agent, prompt)
        if self_restart:
            try:
                _ = await _wait_for_launch(workspace / "restart-queued", "Runtime switch queued")
                await _assert_roster(client, Harness.CLAUDE_CODE, "claude-fixture", "high")
                assert await _waiting(client) == RosterPendingRuntime(
                    harness=Harness.CLAUDE_CODE, model=model, reasoning_effort=effort
                )
            finally:
                (workspace / "release-restart").touch()
        _ = await _await_entry(client, agent, prompt, "completed")
        if not self_restart:
            reply = await client.post(
                _RUNTIME,
                json={
                    "agent": agent,
                    "override": {"model": model, "reasoning_effort": effort},
                    "message": letter,
                },
            )
            assert reply.status_code == 200, reply.text
        switch = (
            "Runtime switched on claude_code from claude-fixture "
            f"(effort high) to {model} (effort {effort})."
        )
        _ = await _await_entry(client, agent, switch, "completed")
        await _assert_roster(client, Harness.CLAUDE_CODE, model, effort)

        _assert_resumed_claude(request.home, workspace, switch, letter, model, effort)


def _assert_resumed_claude(
    home: Path, workspace: Path, switch: str, letter: str, model: str, effort: str
) -> None:
    launches = home / ".claude" / "launches"
    first, successor = (line.split() for line in launches.read_text().splitlines())
    assert (first[0], successor[0]) == ("new", "resume")
    assert first[1] == successor[1] and first[2] != successor[2]
    (record,) = (home / ".claude" / "projects").glob("*/*.jsonl")
    rows = record.read_text().splitlines()
    (notice,) = (row for row in rows if '"type": "user"' in row and switch in row)
    assert notice.count(letter) == 1 and "Recent human-visible exchanges" not in notice
    args = TypeAdapter(list[str]).validate_json((workspace / "claude-launch-args").read_bytes())
    assert f"--resume={first[1]}" in args
    assert args[args.index("--model") + 1] == model
    assert args[args.index("--effort") + 1] == effort


@pytest.mark.parametrize("wake_with_configure", [False, True])
async def test_quiet_cross_harness_switch_delivers_handoff_on_the_next_turn(
    tmp_path: Path, unused_tcp_port: int, wake_with_configure: bool
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    config = raw.model_copy(
        update={
            "claude": _fixture_claude(tmp_path),
            "antigravity": _fixture_agy(tmp_path),
            "port": unused_tcp_port,
        }
    )
    write_host_config(request, config)
    agent = str(entry.agent)
    transcripts = request.home / ".gemini/antigravity-cli/brain"
    handoff = "Harness switched from claude_code to antigravity"

    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _send_chat(client, agent, "earlier user exchange")
        _ = await _await_entry(client, agent, "earlier user exchange", "completed")
        reply = await client.post(
            _RUNTIME,
            json={
                "agent": agent,
                "override": {"harness": "antigravity", "model": "gemini-3.1-pro"},
            },
        )
        assert reply.status_code == 200, reply.text
        await _assert_roster(client, Harness.ANTIGRAVITY, "gemini-3.1-pro", None)
        page = await _read_timeline(client, agent)
        assert page.run_status == "idle"
        assert any(handoff in item.payload for item in page.items)
        assert not list(transcripts.glob("*/.system_generated/logs/transcript_full.jsonl"))

        opening = "Go with the new model" if wake_with_configure else "next real input"
        if wake_with_configure:
            await _configure_with_letter(client, agent, "gemini-3-flash", opening)
        else:
            await _send_chat(client, agent, opening)
        _ = await _await_entry(client, agent, opening, "completed")
        (record,) = transcripts.glob("*/.system_generated/logs/transcript_full.jsonl")
        _assert_cross_harness_input(record.read_text().splitlines()[0], opening)

        followup = "Keep working after the handoff"
        followup_model = "gemini-3.1-pro" if wake_with_configure else "gemini-3-flash"
        await _configure_with_letter(client, agent, followup_model, followup)
        _ = await _await_entry(client, agent, followup, "completed")
        _, second = (
            row for row in record.read_text().splitlines() if '"type": "USER_INPUT"' in row
        )
        assert "Runtime switch from MMHR" in second
        assert second.count(followup) == 1 and "Harness handoff from MMHR" not in second


def _assert_cross_harness_input(given: str, opening: str) -> None:
    assert "Harness handoff from MMHR" in given
    assert "Previous harness: claude_code. Current harness: antigravity." in given
    assert "Recent human-visible exchanges" in given and "earlier user exchange" in given
    assert given.count(opening) == 1


async def _configure_with_letter(
    client: httpx.AsyncClient, agent: str, model: str, message: str
) -> None:
    reply = await client.post(
        _RUNTIME,
        json={"agent": agent, "override": {"model": model}, "message": message},
    )
    assert reply.status_code == 200, reply.text
    await _assert_roster(client, Harness.ANTIGRAVITY, model, None)


async def test_an_exhausted_subscription_balance_does_not_change_delivery(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    account = "subscription-a"
    config = raw.model_copy(
        update={
            "agents": [entry],
            "claude": _fixture_claude(tmp_path),
            "port": unused_tcp_port,
            "subscription_account_aliases": {"claude": account},
        }
    )
    write_host_config(request, config)
    _write_subscription_window(request.home, account, 0, system_clock().now() + timedelta(hours=1))
    agent = str(entry.agent)

    async with _host(request.home, request.config, config.port) as client:
        client.headers["Authorization"] = f"Bearer {_TOKEN}"
        await _send_chat(client, agent, "first real turn")
        _ = await _await_entry(client, agent, "first real turn", "completed")
        await _send_chat(client, agent, "next real turn")
        _ = await _await_entry(client, agent, "next real turn", "completed")

        replies = await _await_replies(client, agent, lambda replies: len(replies) >= 2)
        assert replies == ["reply 1: first real turn", "reply 2: next real turn"]
        entries = _inbox_entries(await _read_timeline(client, agent))
        assert {row.payload for row in entries} == {"first real turn", "next real turn"}
        assert len(entries) == 2
        assert await _read_roster(client) == {agent: Harness.CLAUDE_CODE}


async def _send_chat(client: httpx.AsyncClient, agent: str, text: str) -> None:
    result = await client.post(
        "/host-local/inbox",
        json={
            "agent": agent,
            "operation_key": f"{USER_SEND_OPERATION_PREFIX}{uuid4()}",
            "content": text,
        },
    )
    assert result.is_success, result.text


async def _await_entry(
    client: httpx.AsyncClient, agent: str, text: str, status: str
) -> TimelineItemV4:
    async def look() -> TimelineItemV4 | None:
        for item in _inbox_entries(await _read_timeline(client, agent)):
            if text in item.payload and item.status.value == status:
                return item
        return None

    return await _wait_found(look, f"Expected {status} fixture chat: {text}")


async def _await_replies(
    client: httpx.AsyncClient, agent: str, ready: Callable[[list[str]], bool]
) -> list[str]:
    """The replies the user sees, once they are `ready`."""

    async def look() -> list[str] | None:
        replies = [
            vis.display_text
            for i in (await _read_timeline(client, agent)).items
            if i.kind is TimelineItemKind.ASSISTANT_MESSAGE
            and (vis := evaluate_assistant_visibility(i)).user_facing
        ]
        return replies if ready(replies) else None

    return await _wait_found(look, "The expected replies did not appear")


async def _read_roster(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.post("/host-local/roster", json={})
    assert response.status_code == 200, response.text
    return {
        str(row.agent): row.harness
        for row in AgentRoster.model_validate_json(response.content).agents
    }


async def _read_timeline(client: httpx.AsyncClient, agent: str) -> TimelinePageV4:
    response = await client.post("/host-local/timeline", json={"agent": agent, "limit": 100})
    assert response.status_code == 200, response.text
    return TimelinePageV4.model_validate_json(response.content)


def _inbox_entries(page: TimelinePageV4) -> list[TimelineItemV4]:
    return [entry for entry in page.items if entry.inbox_id is not None]


async def test_attached_home_boot_and_restart_keep_managed_runtime_disabled(
    tmp_path: Path, unused_tcp_port: int
) -> None:
    request, entry = birth_fixture(tmp_path)
    raw = read_config(request.config, home=request.home)
    _ = meiva_token_file(request.home).write_text(_TOKEN)
    meiva_token_file(request.home).chmod(0o600)
    launched = request.home / "agy-launched"
    executable = request.home / "agy-fixture"
    _ = executable.write_text(
        '#!/bin/sh\nif [ "$1" = "usage" ] || { [ "$1" = "--log-file" ] && [ "$3" = "usage" ]; }; then exit 0; fi\n'
        f": > '{launched}'\n",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    config = raw.model_copy(
        update={
            "agents": [entry.model_copy(update={"harness": Harness.ANTIGRAVITY})],
            "port": unused_tcp_port,
            "antigravity": executable,
        }
    )
    write_host_config(request, config)
    writes = birth_writer(request)
    (writes.node.agent_state_dir / str(entry.agent)).mkdir()
    writes.activate(entry.agent)
    set_runner(writes.node.host_db, entry.agent, Runner.BRIDGE)
    _ = writes.accept(
        InboundRequest(
            entry.agent,
            OriginPrincipal(f"agent:{OTHER_AGENT}"),
            OperationKey("pending"),
            InboxKind.PEER,
            "the attached client owns this",
        )
    )
    agent = str(entry.agent)
    for _ in range(2):
        async with _host(request.home, request.config, config.port) as client:
            client.headers["Authorization"] = f"Bearer {_TOKEN}"
            roster = await client.post("/host-local/roster", json={})
            assert roster.status_code == 200, roster.text
            assert roster.json()["agents"][0]["harness"] == "antigravity"
            configure = await client.post(_RUNTIME, json={"agent": agent, "override": None})
            assert configure.status_code == 409, configure.text
            cancelled = await client.post(
                "/host-local/cancel", json={"agent": agent, "turn_id": "fixture-observed-turn"}
            )
            assert cancelled.status_code == 409, cancelled.text
    assert not launched.exists()
    with writes.local_turn_transaction(entry.agent, write=False) as (conn, _):
        assert (
            conn.execute("SELECT 1 FROM sqlite_schema WHERE name='host_turns'").fetchone() is None
        )
