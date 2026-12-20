from __future__ import annotations

import asyncio
import json
import os
import sys
from collections import ChainMap
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.host.env.processes import (
    ProcessHomes,
    external_cli_base_environment,
)
from base.lm.harness import RateLimitObserved
from base.lm.harness.claude.transcript.output_evidence import (
    ClaudeRecordFloor,
    capture_claude_record_floor,
)
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeHostRecord,
    prove_host_turn,
    read_claude_input_timestamp,
    read_host_reply,
)
from services.agent_runner.agent_host.invocation.provider.claude_resident import (
    HostClaudeResident,
    claude_resident,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    HostHarnessOutcome,
    ProviderChatSteering,
)
from services.agent_runner.agent_host.invocation.provider.sdk_tools import HostToolLaunch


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


async def _drop(_record: ClaudeHostRecord) -> None:
    return None


def _kept(_resident: HostClaudeResident) -> None:
    return None


async def _run(
    cfg: HostHarnessConfig,
    key: str,
    content: str,
    resume: str | None = None,
    *,
    steering: ProviderChatSteering | None = None,
) -> HostHarnessOutcome:
    """One turn in a resident CLI opened for it and closed after it, as across a host restart."""
    resident = claude_resident(
        cfg,
        system_clock(),
        key,
        resume,
        identity=None,
        live_reply=False,
        report=_drop,
        ended=_kept,
    )
    if isinstance(resident, HostHarnessOutcome):
        return resident
    async with asyncio.TaskGroup() as tasks:
        failure = await resident.open(tasks)
        if failure is not None:
            _ = await resident.close()
            return failure
        try:
            return await resident.turn(
                HarnessInput.of(key, content),
                tools=cfg.tools,
                steering=steering,
                observe_claude_rate_limit=cfg.observe_claude_rate_limit,
            )
        finally:
            _ = await resident.close()


def _launches(config: HostHarnessConfig) -> list[str]:
    return (config.provider_home / "launches").read_text(encoding="utf-8").splitlines()


async def test_host_observes_only_the_opened_claude_session(config: HostHarnessConfig) -> None:
    observed: list[RateLimitObserved] = []

    async def collect(signal: RateLimitObserved) -> None:
        observed.append(signal)

    ready = replace(config, observe_claude_rate_limit=collect)
    result = await _run(ready, "fixture-key", "fixture quotas")
    assert result.status == "completed" and result.session_id is not None
    [event] = observed
    assert event.session_id == result.session_id
    assert (event.rate_limit_type, event.utilization) == ("seven_day", 0.25)


async def test_host_observes_claude_unified_windows_via_sdk(config: HostHarnessConfig) -> None:
    observed: list[RateLimitObserved] = []

    async def collect(signal: RateLimitObserved) -> None:
        observed.append(signal)

    ready = replace(config, observe_claude_rate_limit=collect)
    result = await _run(ready, "unified-key", "fixture unified quotas")
    assert result.status == "completed" and result.session_id is not None
    assert [
        (event.session_id, event.rate_limit_type, event.utilization, event.resets_at, event.status)
        for event in observed
    ] == [
        (result.session_id, "five_hour", 0.15, 1797800000, "allowed"),
        (result.session_id, "seven_day", 1.0, 1797861600, "rejected"),
    ]


async def test_a_reported_cwd_under_the_workspace_does_not_fail_the_turn(
    config: HostHarnessConfig,
) -> None:
    result = await _run(config, "cd-key", "fixture cd subdirectory")
    assert result.status == "completed" and result.session_id is not None


async def test_fresh_and_resume_use_the_same_record_in_separate_processes(
    config: HostHarnessConfig,
) -> None:
    first = await _run(config, "key-1", "first")
    assert first.status == "completed" and first.session_id is not None, first
    one = prove_host_turn(config.provider_home, config.workspace, first.session_id, "key-1")
    resumed = await _run(config, "key-2", "next", first.session_id)
    assert resumed.status == "completed" and resumed.session_id is not None, resumed
    two = prove_host_turn(
        config.provider_home,
        config.workspace,
        resumed.session_id,
        "key-2",
        floor=resumed.record_floor,
    )
    assert two.start > one.start
    assert resumed.session_id == first.session_id
    assert read_host_reply(config.provider_home, config.workspace, one) == "reply 1: first"
    assert read_host_reply(config.provider_home, config.workspace, two) == "reply 2: next"
    native_time = read_claude_input_timestamp(config.provider_home, config.workspace, two, "key-2")
    assert native_time is not None and native_time.endswith("+00:00")
    assert read_claude_input_timestamp(config.provider_home, config.workspace, two, "key-1") is None
    assert _launches(config)[0].startswith(f"new {first.session_id} ")
    assert _launches(config)[1].startswith(f"resume {first.session_id} ")
    assert len({line.split()[-1] for line in _launches(config)}) == 2
    assert all(not psutil.pid_exists(int(line.split()[-1])) for line in _launches(config))

    path = project_record_path(config.provider_home, config.workspace, first.session_id)
    _ = path.write_bytes(path.read_bytes().replace(b"reply 1: first", b"reply 1: falsE"))
    with pytest.raises(RuntimeError, match="sealed span"):
        _ = read_host_reply(config.provider_home, config.workspace, one)


async def test_uncertain_turn_is_not_launched_again(config: HostHarnessConfig) -> None:
    result = await _run(config, "possibly-sent", "disconnect")
    assert result.status == "unknown", result
    attempts = _launches(config)
    assert len(attempts) == 1
    assert await _run(config, "possibly-sent", "disconnect") == HostHarnessOutcome(
        "unknown", result.session_id, "fresh session already has a record"
    )
    assert _launches(config) == attempts
    assert not psutil.pid_exists(int(attempts[0].split()[-1]))


async def test_live_success_without_record_stop_does_not_prove_completion(
    config: HostHarnessConfig,
) -> None:
    result = await _run(config, "live-only", "omit transcript stop")
    assert result.status == "completed" and result.session_id is not None, result
    with pytest.raises(RuntimeError, match="closing row"):
        _ = prove_host_turn(config.provider_home, config.workspace, result.session_id, "live-only")


async def test_cancel_reaps_process_without_admitting_a_result(config: HostHarnessConfig) -> None:
    task = asyncio.create_task(_run(config, "cancelled", "wait"))
    async with asyncio.timeout(5):
        while not (config.provider_home / "launches").exists():
            await asyncio.sleep(0.025)
        await asyncio.sleep(0.15)
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await task
    assert not psutil.pid_exists(int(_launches(config)[0].split()[-1]))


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
    assert result.status == "completed" and result.session_id is not None, result
    evidence = prove_host_turn(config.provider_home, config.workspace, result.session_id, "env")
    observed = json.loads(read_host_reply(config.provider_home, config.workspace, evidence))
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
        assert result.status == "completed" and result.session_id is not None
        session = result.session_id
        evidence = prove_host_turn(
            config.provider_home, config.workspace, session, key, floor=result.record_floor
        )
        reply: object = json.loads(
            read_host_reply(config.provider_home, config.workspace, evidence)
        )
        assert reply == {
            "mode": "bypassPermissions" if approved else "default",
            "allowed": sorted(allowed),
            "host_mcp": False,
            "codeact": True,
            "send_advertised": sdk_access,
            "sdk_env": [
                str(Path(__file__).resolve().parents[6] / "base/host/env/harness/meiva_python.sh"),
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
    assert result.status == "completed" and result.session_id is not None, result
    evidence = prove_host_turn(
        config.provider_home, config.workspace, result.session_id, "sdk-home"
    )
    assert read_host_reply(config.provider_home, config.workspace, evidence) == str(host_home)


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


async def test_resume_verifies_only_new_records_when_history_exceeds_budget(
    config: HostHarnessConfig,
) -> None:
    first = await _run(config, "first", "opening")
    assert first.status == "completed" and first.session_id is not None
    record = project_record_path(config.provider_home, config.workspace, first.session_id)
    opening = prove_host_turn(config.provider_home, config.workspace, first.session_id, "first")
    line = (json.dumps({"type": "mode", "padding": "x" * (1024 * 1024)}) + "\n").encode()
    with record.open("ab") as output:
        for _ in range(17):
            _ = output.write(line)
    floor = record.stat().st_size
    assert floor > MAX_BLOCK_BYTES
    resumed = await _run(config, "second", "continued", first.session_id)
    assert resumed.status == "completed" and resumed.record_floor is not None
    continued = prove_host_turn(
        config.provider_home,
        config.workspace,
        first.session_id,
        "second",
        floor=resumed.record_floor,
    )
    assert continued.start == floor
    assert read_host_reply(config.provider_home, config.workspace, continued).endswith(
        ": continued"
    )
    assert read_host_reply(config.provider_home, config.workspace, opening) == "reply 1: opening"

    with record.open("r+b") as stream:
        _ = stream.seek(floor - 2)
        _ = stream.write(b" ")
    with pytest.raises(RuntimeError, match="source_changed"):
        _ = prove_host_turn(
            config.provider_home,
            config.workspace,
            first.session_id,
            "second",
            floor=resumed.record_floor,
        )


def test_appended_row_over_budget_has_no_completion_proof(config: HostHarnessConfig) -> None:
    session_id = "0190a000-0000-7536-8406-fefa6ac4f77a"
    record = project_record_path(config.provider_home, config.workspace, session_id)
    record.parent.mkdir(parents=True)
    _ = record.write_bytes(b'{"type":"mode"}\n')
    floor = capture_claude_record_floor(config.provider_home, config.workspace, session_id)
    assert isinstance(floor, ClaudeRecordFloor)
    with record.open("ab") as output:
        _ = output.write(b'{"type":"mode","oversized":"' + b"x" * MAX_BLOCK_BYTES + b'"}\n')
    with pytest.raises(RuntimeError, match="over_budget"):
        _ = prove_host_turn(
            config.provider_home, config.workspace, session_id, "oversize", floor=floor
        )


@pytest.mark.parametrize("absorb", [True, False])
async def test_claude_host_keeps_the_reader_for_the_steered_prompt(
    config: HostHarnessConfig, absorb: bool
) -> None:
    pending = [HarnessInput.of("steered", "added request")]
    acknowledgements: list[str] = []
    rejected: list[str] = []

    async def prepare() -> HarnessInput | None:
        return pending.pop() if pending else None

    prompt = "fixture absorb next message" if absorb else "fixture defer next message"
    async with asyncio.timeout(5):
        outcome = await _run(
            config,
            "opening",
            prompt,
            steering=ProviderChatSteering(
                asyncio.Event(), prepare, acknowledgements.append, rejected.append
            ),
        )
    assert acknowledgements == ["steered"] and rejected == []
    assert outcome.status == "completed" and outcome.session_id is not None
    assert outcome.input_keys == (("opening", "steered") if absorb else ("opening",))
    first = prove_host_turn(
        config.provider_home,
        config.workspace,
        outcome.session_id,
        "opening",
        input_keys=outcome.input_keys,
    )
    assert prompt in read_host_reply(config.provider_home, config.workspace, first)
    if absorb:
        assert outcome.following == ()
        assert read_claude_input_timestamp(config.provider_home, config.workspace, first, "steered")
    else:
        [following] = outcome.following
        assert following.input_keys == ("steered",)
        second = prove_host_turn(
            config.provider_home, config.workspace, outcome.session_id, "steered"
        )
        assert "added request" in read_host_reply(config.provider_home, config.workspace, second)
    assert len(_launches(config)) == 1


async def test_claude_host_hands_every_waiting_input_to_the_running_turn(
    config: HostHarnessConfig,
) -> None:
    pending = [HarnessInput.of("second", "later request"), HarnessInput.of("first", "a request")]
    acknowledgements: list[str] = []

    async def prepare() -> HarnessInput | None:
        return pending.pop() if pending else None

    async with asyncio.timeout(5):
        outcome = await _run(
            config,
            "opening",
            "fixture absorb two messages",
            steering=ProviderChatSteering(
                asyncio.Event(), prepare, acknowledgements.append, _unexpected_rejection
            ),
        )
    assert acknowledgements == ["first", "second"], "the CLI receives both without a wait"
    assert outcome.status == "completed" and outcome.session_id is not None
    assert outcome.input_keys == ("opening", "first", "second") and outcome.following == ()
    proof = prove_host_turn(
        config.provider_home,
        config.workspace,
        outcome.session_id,
        "opening",
        input_keys=outcome.input_keys,
    )
    assert proof.input_keys == outcome.input_keys


def _unexpected_rejection(key: str) -> None:
    raise AssertionError(f"steered input {key} was rejected")


async def test_claude_context_usage_reaches_the_resident_meter(config: HostHarnessConfig) -> None:
    readings: list[tuple[int, int | None]] = []
    resident = claude_resident(
        config,
        system_clock(),
        "fixture context",
        None,
        identity=None,
        live_reply=False,
        report=_drop,
        ended=_kept,
        on_context_usage=lambda event: readings.append((event.used_tokens, event.window_tokens)),
    )
    assert not isinstance(resident, HostHarnessOutcome)
    async with asyncio.TaskGroup() as tasks:
        assert await resident.open(tasks) is None
        try:
            result = await resident.turn(
                HarnessInput.of("fixture context", "fixture ordinary"),
                tools=config.tools,
                observe_claude_rate_limit=config.observe_claude_rate_limit,
            )
            assert result.status == "completed", result
        finally:
            _ = await resident.close()
    assert readings and readings[-1] == (130, 1_000_000)
