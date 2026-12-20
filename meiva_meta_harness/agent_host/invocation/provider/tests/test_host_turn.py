from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import ChainMap
from collections.abc import AsyncIterator
from contextlib import aclosing, nullcontext
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.host.env.processes import ProcessHomes, external_cli_base_environment
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.provider.claude_record import (
    read_claude_turn_reply,
    scan_claude_record,
)
from meiva_meta_harness.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.session_open import (
    open_host_claude_session,
    opened_identity,
)
from meiva_meta_harness.harness.claude.delivery import key_uuid
from meiva_meta_harness.harness.delivery import HarnessInput
from meiva_meta_harness.harness.events import BridgeEvent, TurnCompleted


@pytest.fixture
def config(tmp_path: Path) -> HostHarnessConfig:
    root = tmp_path.resolve()
    workspace, home = root / "work", root / ".claude"
    workspace.mkdir()
    home.mkdir()
    stub = root / "claude"
    script = Path(__file__).with_name("host_claude_cli.py")
    _ = stub.write_text(
        f"#!{sys.executable}\n{script.read_text(encoding='utf-8')}", encoding="utf-8"
    )
    stub.chmod(0o700)
    host_home = root / "host-home"
    meiva_home = root / "meiva-home"
    base = external_cli_base_environment(
        environ={"HOME": str(root), "PATH": os.environ.get("PATH", os.defpath)},
        homes=ProcessHomes(root, host_home, meiva_home),
        launch_facts={},
    )
    return HostHarnessConfig(
        Harness.CLAUDE_CODE,
        workspace,
        base,
        stub,
        home,
        meiva_home=meiva_home,
    )


async def _terminal(events: AsyncIterator[BridgeEvent]) -> TurnCompleted:
    async with asyncio.timeout(6):
        async for event in events:
            if isinstance(event, TurnCompleted):
                return event
    raise AssertionError("Claude closed before completing the turn")


async def _run(
    config: HostHarnessConfig,
    key: str,
    content: str,
    resume: str | None = None,
) -> TurnCompleted:
    expected = resume or key_uuid(f"host-session:{key}")
    session = open_host_claude_session(
        config,
        system_clock(),
        fresh=expected if resume is None else None,
        live_reply=False,
    )
    await session.start(resume=resume)
    try:
        assert opened_identity(session, expected) == expected
        async with aclosing(session.events()) as events:
            await session.deliver([HarnessInput.of(key, content)])
            return await _terminal(events)
    finally:
        await session.close()


def _recorded_reply(config: HostHarnessConfig, session_id: str, key: str) -> str:
    context, scan = scan_claude_record(
        config.provider_home,
        config.workspace,
        session_id,
        (key,),
        now=system_clock().now(),
        writer_alive=False,
    )
    [turn] = [turn for turn in scan.turns if turn.input_keys == (key,)]
    assert context is not None and turn.status is ProjectedTurnStatus.COMPLETED
    turn_id = turn.result.provider_turn_id
    assert turn_id is not None
    return read_claude_turn_reply(context, turn_id)


async def test_resident_claude_delivers_successive_inputs_on_one_event_stream(
    config: HostHarnessConfig,
) -> None:
    identity = key_uuid("host-session:one")
    session = open_host_claude_session(config, system_clock(), fresh=identity, live_reply=False)
    await session.start()
    pid = session.cli_pid
    assert pid is not None
    try:
        async with aclosing(session.events()) as events:
            await session.deliver([HarnessInput.of("one", "first")])
            first = await _terminal(events)
            await session.deliver([HarnessInput.of("two", "next")])
            second = await _terminal(events)
        assert first.session_id == second.session_id == identity
        assert first.turn_id != second.turn_id
        assert session.cli_pid == pid
        assert _recorded_reply(config, identity, "one") == "reply 1: first"
        assert _recorded_reply(config, identity, "two") == "reply 2: next"
    finally:
        await session.close()
    assert not psutil.pid_exists(pid)


async def test_claude_resume_reads_the_same_record(config: HostHarnessConfig) -> None:
    first = await _run(config, "start-key", "first")
    assert first.session_id is not None
    second = await _run(config, "resume-key", "next", first.session_id)
    assert second.session_id == first.session_id
    assert _recorded_reply(config, first.session_id, "resume-key") == "reply 2: next"


async def test_live_success_without_record_stop_does_not_project_completion(
    config: HostHarnessConfig,
) -> None:
    live = await _run(config, "live-only", "omit transcript stop")
    assert not live.is_error and live.session_id is not None
    _, scan = scan_claude_record(
        config.provider_home,
        config.workspace,
        live.session_id,
        ("live-only",),
        now=system_clock().now(),
        writer_alive=False,
    )
    assert not any(turn.status is ProjectedTurnStatus.COMPLETED for turn in scan.turns)


async def test_turn_passes_configured_proxy_and_no_ambient_credentials(
    config: HostHarnessConfig,
) -> None:
    hostile = {
        "HOME": "/attacker-home",
        "PATH": os.environ.get("PATH", os.defpath),
        "HTTPS_PROXY": "https://fixture.invalid:8443",
        "ANTHROPIC_API_KEY": "provided-fixture",
        "ANTHROPIC_AUTH_TOKEN": "provided-fixture",
        "CLAUDE_CODE_OAUTH_TOKEN": "provided-fixture",
        "CLAUDE_CONFIG_DIR": str(config.workspace),
        "CODEX_HOME": str(config.workspace),
        "OPENAI_API_KEY": "provided-fixture",
        "MEIVA_CLUSTER_SECRET": "provided-fixture",
    }
    base = external_cli_base_environment(
        environ=hostile,
        homes=ProcessHomes(
            config.provider_home.parent,
            config.workspace.parent / "host-home",
            config.workspace.parent / "meiva-home",
        ),
        launch_facts={},
    )
    matched = replace(config, environ=base, parent_environ=ChainMap(hostile, os.environ))
    result = await _run(matched, "env", "check provider environment")
    assert not result.is_error and result.session_id is not None, result
    observed = json.loads(_recorded_reply(config, result.session_id, "env"))
    assert observed["HOME"] == str(config.provider_home.parent)
    assert observed["HTTPS_PROXY"] == "https://fixture.invalid:8443"
    assert observed["MEIVA_NODE_HOME"] == str(config.workspace.parent / "host-home")
    assert observed["CLAUDE_CODE_SDK_READS_SESSION_STATE"] == "1"
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "OPENAI_API_KEY",
        "MEIVA_CLUSTER_SECRET",
        "PYTEST_CURRENT_TEST",
    ):
        assert observed[name] == ""
    assert not config.executable.with_name("version-probe").exists()


@pytest.mark.parametrize("sdk_access", [False, True], ids=["sdk-disabled", "sdk-authorized"])
@pytest.mark.parametrize("approved", [False, True], ids=["provider-approval", "node-authorized"])
async def test_claude_cli_uses_the_host_permissions_on_start_and_resume(
    config: HostHarnessConfig, approved: bool, sdk_access: bool
) -> None:
    ready = replace(
        config,
        harness_skip_permissions=approved,
        tools=HostToolLaunch(
            config.provider_home / "fixture.sock",
            Path(sys.executable),
            lambda _: nullcontext(),
            may_ask=True,
            may_identify=sdk_access,
            may_send=sdk_access,
            may_spawn=True,
            peer_tools=("get_status",) if sdk_access else (),
        ),
    )
    allowed: list[str] = []
    session = None
    for key in ("permission-start", "permission-resume"):
        result = await _run(ready, key, "read fixture permission mode", session)
        assert not result.is_error and result.session_id is not None
        session = result.session_id
        reply = json.loads(_recorded_reply(config, session, key))
        assert reply == {
            "mode": "bypassPermissions" if approved else "default",
            "allowed": sorted(allowed),
            "host_mcp": False,
            "codeact": True,
            "send_advertised": sdk_access,
            "sdk_env": [
                str(
                    Path(__file__).resolve().parents[5]
                    / "meiva_meta_harness/host/env/harness/meiva_python.sh"
                ),
                sys.executable,
                str(config.provider_home / "fixture.sock"),
            ],
            "managed": False,
            "scrubbed": False,
        }


async def test_the_sdk_under_a_launched_harness_resolves_the_host_home(
    config: HostHarnessConfig,
) -> None:
    # The provider's HOME holds a legacy `.meiva`; the SDK must still resolve the host's home.
    host_home = Path(config.environ["MEIVA_NODE_HOME"])
    host_home.mkdir(exist_ok=True)
    (Path(config.environ["HOME"]) / ".meiva").mkdir(exist_ok=True)
    ready = replace(
        config,
        tools=HostToolLaunch(
            config.provider_home / "fixture.sock", Path(sys.executable), lambda _: nullcontext()
        ),
    )
    result = await _run(ready, "sdk-home", "resolve the sdk home")
    assert not result.is_error and result.session_id is not None, result
    assert _recorded_reply(config, result.session_id, "sdk-home") == str(host_home)


async def test_sdk_tools_without_a_host_home_are_refused(config: HostHarnessConfig) -> None:
    ready = replace(
        config,
        meiva_home=None,
        tools=HostToolLaunch(
            config.provider_home / "fixture.sock", Path(sys.executable), lambda _: nullcontext()
        ),
    )
    with pytest.raises(ValueError, match="requires the host home"):
        _ = await _run(ready, "no-home", "resolve the sdk home")
