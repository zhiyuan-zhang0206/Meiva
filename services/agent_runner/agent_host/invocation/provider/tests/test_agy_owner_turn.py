import asyncio
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from base.agents.history.timeline_item import TimelineItem
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness import TurnCompleted, TurnOrigin, TurnStarted
from base.lm.harness.antigravity import AntigravityConfig
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.delivery import HarnessInput, ImageBlock
from base.lm.harness.wiring import open_antigravity_session
from services.agent_runner.agent_host.invocation.provider.agy_background_record import (
    AgyBackgroundRecord,
    prove_agy_background_reply,
    read_agy_background_reply,
)
from services.agent_runner.agent_host.invocation.provider.agy_mcp_sdk import owner_action_scopes
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyOwnerRecord,
    AgyOwnerRecordError,
    agy_owner_record_path,
    prove_agy_owner_turn,
    read_agy_owner_reply,
    read_agy_reply_blocks,
    read_agy_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import (
    OwnerAgyResident,
    OwnerHarnessConfig,
    run_owner_turn,
)
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps


def _fixture_config(workspace: Path, home: Path) -> OwnerHarnessConfig:
    executable = home / "agy"
    fixture = Path(__file__).with_name("owner_agy_cli.py").read_text(encoding="utf-8")
    _ = executable.write_text(f"#!{sys.executable}\n{fixture}")
    executable.chmod(0o700)
    return OwnerHarnessConfig(Harness.ANTIGRAVITY, workspace, {"HOME": str(home)}, executable, home)


async def _run(
    config: OwnerHarnessConfig,
    key: str,
    text: str,
    resume: str | None = None,
    *,
    images: tuple[ImageBlock, ...] = (),
) -> AgyOwnerRecord:
    result = await run_owner_turn(
        config,
        HarnessInput.of(key, text, images),
        resume=resume,
        clock=system_clock(),
    )
    assert result.status == "completed" and result.session_id, result
    assert result.agy_projection and result.agy_stop_reason, result
    return prove_agy_owner_turn(
        config.provider_home, result.session_id, key, result.agy_projection, result.agy_stop_reason
    )


@pytest.mark.parametrize("allows_images", [True, False])
async def test_antigravity_owner_pins_reply_bytes_across_a_new_process(
    tmp_path: Path, allows_images: bool
) -> None:
    root = tmp_path.resolve()
    workspace, home = root / "work", root / "provider"
    workspace.mkdir()
    home.mkdir()
    config = _fixture_config(workspace, home)
    if not allows_images:
        (home / "no-images").touch()
    first = await _run(
        config, "input-one", "same repeated text", images=(ImageBlock("image/png", "YQ=="),)
    )
    second = await _run(config, "input-two", "same repeated text", first.session_id)
    assert first.turn_id != second.turn_id
    assert first.session_id == second.session_id
    assert read_agy_owner_reply(home, first) == "reply 1: same repeated text"
    assert read_agy_owner_reply(home, second) == "reply 2: same repeated text"
    assert len(set((home / "launches").read_text().splitlines())) == 2
    path = agy_owner_record_path(home, first.session_id)
    previous_bytes = path.read_bytes()[first.start : first.end]
    assert (b'"media": [{"type": "image"}]' in previous_bytes) is allows_images
    old = AgyOwnerRecord(
        session_id=first.session_id,
        turn_id=first.turn_id,
        start=first.start,
        end=first.end,
        digest=sha256(previous_bytes).hexdigest(),
    )
    assert read_agy_owner_reply(home, old) == "reply 1: same repeated text"
    assert read_agy_reply_blocks(home, old) == ("reply 1: same repeated text",)
    assert read_agy_reply_with_work(home, old, "input-one", project_reply="\n".join) is None
    _ = path.write_bytes(path.read_bytes().replace(b"reply 2", b"reply x"))
    with pytest.raises(AgyOwnerRecordError, match="sealed span"):
        _ = read_agy_owner_reply(home, second)


async def test_antigravity_owner_requires_current_projection_and_seals_multi_step_turn(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    (root / "multi-step").touch()
    (root / "refuse").touch()
    config = _fixture_config(root, root)
    steps: list[TimelineItem] = []

    async def publish(step: TimelineItem) -> None:
        steps.append(step)

    result = await run_owner_turn(
        config,
        HarnessInput.of("input-one", "fixture text"),
        resume=None,
        clock=system_clock(),
        work=ProviderWorkSteps(publish),
    )
    assert ("agent_code", "read_file") in {(item.kind, item.source) for item in steps}
    assert {item.activity_pending for item in steps if item.kind == "code_output"} == {True, None}
    witness = result.agy_projection
    assert result.status == "completed" and result.session_id and witness, result
    assert result.agy_stop_reason == "refusal"
    verified = prove_agy_owner_turn(root, result.session_id, "input-one", witness, "refusal")
    assert verified.provider_status == "refused"
    assert len(verified.planner_offsets) == 2
    assert read_agy_reply_blocks(root, verified) == (
        "intermediate planner step",
        "reply 1: fixture text",
    )
    assert (
        read_agy_owner_reply(root, verified) == "intermediate planner step\nreply 1: fixture text"
    )
    _assert_recovered_work(root, verified)

    with pytest.raises(AgyOwnerRecordError, match="unique current input"):
        _ = prove_agy_owner_turn(root, result.session_id, "another-input", witness, "refusal")
    position, _digest = witness.planner_rows[-1]
    wrong = replace(witness, planner_rows=(*witness.planner_rows[:-1], (position, "0" * 64)))
    with pytest.raises(AgyOwnerRecordError, match="completed ACP projection"):
        _ = prove_agy_owner_turn(root, result.session_id, "input-one", wrong, "refusal")


def _assert_recovered_work(root: Path, verified: AgyOwnerRecord) -> None:
    work = read_agy_reply_with_work(root, verified, "input-one", project_reply="\n".join)
    assert work is not None
    text, recovered_steps = work
    assert text == "intermediate planner step\nreply 1: fixture text"
    assert [item.source for item in recovered_steps if item.kind == "agent_code"] == ["read_file"]
    assert [item.payload for item in recovered_steps if item.kind == "code_output"] == ["fixture"]
    assert read_agy_reply_with_work(root, verified, "other", project_reply="\n".join) is None
    assert read_agy_reply_with_work(root, verified, "input-one", project_reply=lambda _: None) == (
        None,
        recovered_steps,
    )


@pytest.mark.parametrize(
    ("scenario", "status", "text"),
    [("blank", None, ""), ("reject-tool", "permission_denied", "reply 1: fixture text")],
)
async def test_antigravity_owner_settles_proven_non_reply_or_tool_denial(
    tmp_path: Path, scenario: str, status: str | None, text: str
) -> None:
    root = tmp_path.resolve()
    (root / scenario).touch()
    result = await _run(_fixture_config(root, root), "input-one", "fixture text")
    assert result.provider_status == status
    assert read_agy_owner_reply(root, result) == text


async def test_antigravity_full_permissions_preserve_resident_scope_and_cold_resume(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    (root / "skip-permissions").touch()
    (root / "reject-tool").touch()
    config = replace(_fixture_config(root, root), harness_skip_permissions=True)

    async def publish(_: AgyBackgroundRecord) -> None:
        pytest.fail("fixture has no detached publication")

    async with asyncio.TaskGroup() as tasks:
        resident = OwnerAgyResident(config, None, system_clock(), publish, tasks)
        try:
            first = await resident.turn(HarnessInput.of("input-one", "first"))
            second = await resident.turn(HarnessInput.of("input-two", "second"))
            assert first.status == second.status == "completed"
            assert first.session_id and first.session_id == second.session_id
        finally:
            assert await resident.close() == (True, 0)

    reopened = await _run(config, "input-three", "third", first.session_id)
    assert reopened.session_id == first.session_id
    assert reopened.provider_status == "permission_denied"
    assert read_agy_owner_reply(root, reopened) == "reply 3: third"
    launches = (root / "launches").read_text().splitlines()
    assert len(launches) == len(set(launches)) == 2


async def test_antigravity_native_background_reply_has_its_own_sealed_span(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "background").touch()
    config = _fixture_config(root, root)
    session = open_antigravity_session(
        AntigravityConfig(
            cwd=root, executable=(str(config.executable),), require_output_attribution=True
        ),
        environ=config.environ,
        binding=SessionBinding(),
        clock=system_clock(),
    )
    started = None
    try:
        async with asyncio.timeout(8):
            await session.start()
            await session.deliver((HarnessInput.of("foreground", "fixture text"),))
            async for event in session.events():
                if isinstance(event, TurnCompleted) and event.text == "reply 1: fixture text":
                    (root / "release-background").touch()
                if isinstance(event, TurnStarted) and event.origin is TurnOrigin.HARNESS:
                    started = event
                if (
                    isinstance(event, TurnCompleted)
                    and started
                    and event.turn_id == started.turn_id
                ):
                    assert session.session_id
                    proof = prove_agy_background_reply(root, session.session_id, started, event)
                    reopened = AgyBackgroundRecord.model_validate_json(proof.model_dump_json())
                    assert read_agy_background_reply(root, reopened) == "detached fixture reply"
                    with pytest.raises(AgyOwnerRecordError, match="live attribution"):
                        _ = prove_agy_background_reply(
                            root, session.session_id, started, replace(event, text="foreign text")
                        )
                    break
            else:
                pytest.fail("The ACP process ended without its detached reply")
    finally:
        await session.close()


@pytest.mark.parametrize(
    ("exit_early", "status", "retirement_confirmed"),
    [(False, "completed", True), (True, "unknown", False)],
)
async def test_resident_retirement_requires_terminal_foreground_evidence(
    tmp_path: Path, exit_early: bool, status: str, retirement_confirmed: bool
) -> None:
    root = tmp_path.resolve()
    if exit_early:
        (root / "exit-before-terminal").touch()

    async def publish(_: AgyBackgroundRecord) -> None:
        pytest.fail("fixture has no detached publication")

    async with asyncio.TaskGroup() as tasks:
        resident = OwnerAgyResident(
            _fixture_config(root, root), None, system_clock(), publish, tasks
        )
        try:
            async with asyncio.timeout(8):
                result = await resident.turn(HarnessInput.of("input-one", "fixture text"))
            assert result.status == status
        finally:
            assert await resident.close() == (retirement_confirmed, 0)


def test_antigravity_sdk_scope_requires_known_tool_and_matching_single_use_review(
    tmp_path: Path,
) -> None:
    scope = owner_action_scopes(
        Path(sys.executable),
        tmp_path / "owner.sock",
        lambda pid, session: pid == 7 and session == "current",
        allow_send=True,
    )
    identity, send = scope
    assert identity.server is send.server
    assert identity.server.as_wire()["command"] == sys.executable
    params: dict[str, object] = {
        "sessionId": "current",
        "toolCall": {
            "toolCallId": "call",
            "name": "mcp_meiva_owner_send_message",
            "rawInput": {
                "toolSummary": "Send agent message",
                "target": "0190a000-0000-7000-8000-000000000001",
                "content": "fixture",
                "operation_key": "operation",
            },
        },
        "options": [{"kind": "allow_once", "optionId": "approved"}],
    }
    assert send.option(params, "current") == "approved"
    assert send.authorize(7, "current")
    assert not send.authorize(8, "current")
    assert send.option(params, "old") is None
    assert identity.option(params, "current") is None
    assert (
        send.option(
            {**params, "options": [{"kind": "allow_always", "optionId": "approved"}]}, "current"
        )
        is None
    )
    other_call = {
        "toolCallId": "call",
        "name": send.name,
        "rawInput": {"toolSummary": "Some other work"},
    }
    assert send.option({**params, "toolCall": other_call}, "current") is None
    bad_args = {
        "toolCallId": "call",
        "name": send.name,
        "rawInput": {
            "toolSummary": "Send agent message",
            "target": True,
            "content": "fixture",
            "operation_key": "operation",
        },
    }
    assert send.option({**params, "toolCall": bad_args}, "current") is None
    assert (
        len(
            owner_action_scopes(
                Path(sys.executable), tmp_path / "owner.sock", send.authorize, allow_send=False
            )
        )
        == 1
    )


def test_managed_spawn_scope_requires_its_separate_parent_grant(tmp_path: Path) -> None:
    python = Path(sys.executable)
    socket = tmp_path / "owner.sock"

    def same_claim(pid: int, session: str) -> bool:
        return pid == 7 and session == "current"

    without = owner_action_scopes(python, socket, same_claim, allow_send=True)
    with_spawn = owner_action_scopes(
        python,
        socket,
        same_claim,
        allow_send=True,
        spawn_authority=(same_claim, lambda spawn: spawn.harness in (None, Harness.CODEX)),
    )
    assert len(without) == 2
    spawn = with_spawn[-1]
    assert spawn.name == "mcp_meiva_owner_spawn_agent"
    assert "--allow-spawn" in spawn.server.args
    assert all("--allow-spawn" not in item.server.args for item in without)
    assert spawn.authorize(7, "current")
    assert not spawn.authorize(8, "current")
    options = [{"kind": "allow_once", "optionId": "yes"}]

    def request(raw: dict[str, object]) -> dict[str, object]:
        return {
            "sessionId": "current",
            "options": options,
            "toolCall": {"toolCallId": "x", "name": spawn.name, "rawInput": raw},
        }

    label: dict[str, object] = {"toolSummary": "Spawn managed agent"}
    valid: dict[str, object] = {**label, "operation_key": "stable", "prompt": "fixture"}
    assert spawn.option(request(valid), "current") == "yes"
    assert spawn.option(request(valid), "other-session") is None
    bad_inputs: tuple[dict[str, object], ...] = (
        label,
        {**valid, "operation_key": None},
        {**valid, "parent": "caller-chosen"},
        {**valid, "harness": "meiva"},
        {**valid, "harness": "antigravity"},
        {**valid, "machine": "other"},
        {**valid, "provider_home": "caller-chosen"},
    )
    for invalid in bad_inputs:
        assert spawn.option(request(invalid), "current") is None
    selected = {**valid, "harness": "codex", "model": "fixture"}
    assert spawn.option(request(selected), "current") == "yes"
