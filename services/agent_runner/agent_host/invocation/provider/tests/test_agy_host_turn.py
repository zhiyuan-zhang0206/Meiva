import asyncio
import json
import sys
from collections.abc import AsyncIterator, Generator
from contextlib import aclosing, contextmanager, nullcontext
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest

from base.agents.history.timeline_item import TimelineItem
from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness import (
    BridgeEvent,
    InputInContext,
    ProviderRecordProjection,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.antigravity import AgySession, AntigravityConfig
from base.lm.harness.antigravity.transcript.input_store import (
    BoundInput,
    input_row_digest,
    inputs_path_for,
    record_bound_inputs,
    record_sent_input,
)
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.delivery import HarnessInput, ImageBlock
from base.lm.harness.wiring import open_antigravity_session
from services.agent_runner.agent_host.invocation.provider.agy_background_record import (
    AgyBackgroundRecord,
    prove_agy_background_reply,
    read_agy_background_reply,
)
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyHostRecord,
    AgyHostRecordError,
    agy_host_record_path,
    prove_agy_host_turn,
    read_agy_host_reply,
    read_agy_input_timestamp,
    read_agy_reply_blocks,
    read_agy_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.foreground import (
    ObservedHostTurn,
    ProviderChatSteering,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostAgyResident,
    HostHarnessConfig,
    HostHarnessOutcome,
)
from services.agent_runner.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps

_WORK_SESSION = "0190a000-0000-4bd3-82eb-6fb7b2cd36c8"


def _command_launch(step: int, *, session: str = _WORK_SESSION) -> dict[str, object]:
    return {
        "type": "GENERIC",
        "source": "MODEL",
        "status": "RUNNING",
        "step_index": step,
        "content": f"Created At: 2026-12-14T04:10:00Z\nTool is running as a background task with task id: {session}/task-{step}",
    }


def _task_notice(
    step: int,
    *,
    code: int = 0,
    source: str = "SYSTEM",
    session: str = _WORK_SESSION,
    body: str | None = None,
) -> dict[str, object]:
    sender = f"{session}/task-{step}"
    result = (
        f"Native command result\nCommand exited with code {code}.\n\nCommand output:\nfixture output"
        if body is None
        else body
    )
    return {
        "type": "SYSTEM_MESSAGE",
        "source": source,
        "status": "DONE",
        "content": (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
            "It is provided by the system as important information to pay attention to.\n\n"
            f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-14T04:10:05Z sender={sender} "
            f'priority=MESSAGE_PRIORITY_HIGH content=Task id "{sender}" finished with result:\n'
            f"{result}\n</SYSTEM_MESSAGE>"
        ),
    }


def _read_command_work(
    home: Path, rows: list[dict[str, object]], *, tail: dict[str, object] | None = None
) -> tuple[TimelineItem, ...]:
    ledger = inputs_path_for(home, _WORK_SESSION)
    ledger.parent.mkdir(parents=True)
    native = ledger.with_name("transcript_full.jsonl")
    text = "fixture input"
    prompt = {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }
    final = {
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "content": "fixture reply",
    }
    body = bytearray()
    planner_offsets: list[int] = []
    for row in [prompt, *rows, final]:
        if row["type"] == "PLANNER_RESPONSE":
            planner_offsets.append(len(body))
        body.extend(json.dumps(row).encode() + b"\n")
    evidence = AgyHostRecord(
        version=2,
        session_id=_WORK_SESSION,
        turn_id=f"agy:{planner_offsets[-1]}",
        start=0,
        end=len(body),
        digest=sha256(body).hexdigest(),
        planner_offsets=tuple(planner_offsets),
        stop_reason="end_turn",
    )
    if tail is not None:
        body.extend(json.dumps(tail).encode() + b"\n")
    _ = native.write_bytes(body)
    record_sent_input(
        ledger,
        key="fixture-input",
        min_offset=0,
        text_sha256=sha256(text.encode()).hexdigest(),
        image_count=0,
    )
    record_bound_inputs(ledger, {0: BoundInput("fixture-input", 0, input_row_digest(prompt))})
    projected = read_agy_reply_with_work(home, evidence, "fixture-input", project_reply="\n".join)
    assert projected is not None and projected[0] == "fixture reply"
    return projected[1]


def _tool_planner(names: list[str]) -> dict[str, object]:
    return {
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "step_index": 0,
        "tool_calls": [{"name": name, "args": {}} for name in names],
    }


def test_sealed_agy_work_uses_native_planner_and_tool_result_timestamps(tmp_path: Path) -> None:
    planner = {
        **_tool_planner(["read_file"]),
        "thinking": "Plan the read",
        "created_at": "2026-12-14T04:10:00Z",
    }
    result: dict[str, object] = {
        "type": "GENERIC",
        "source": "MODEL",
        "status": "DONE",
        "step_index": 1,
        "content": "Completed At: 2026-12-14T04:10:05Z\nFile output",
        "created_at": "2026-12-14T04:10:02Z",
    }
    work = _read_command_work(tmp_path, [planner, result])
    (thought,) = [item for item in work if item.kind == "agent_reasoning"]
    (output,) = [item for item in work if item.kind == "code_output"]
    assert (thought.started_at, thought.ended_at) == (
        "2026-12-14T04:10:00+00:00",
        "2026-12-14T04:10:05+00:00",
    )
    assert (output.started_at, output.ended_at) == (
        "2026-12-14T04:10:02+00:00",
        "2026-12-14T04:10:05+00:00",
    )


def test_sealed_concurrent_commands_recover_all_attributed_work(tmp_path: Path) -> None:
    command_slots = {41, 47}
    names = ["run_command" if i in command_slots else "read_file" for i in range(1, 67)]
    results: list[dict[str, object]] = [
        _command_launch(i)
        if i in command_slots
        else {
            "type": "GENERIC",
            "source": "MODEL",
            "status": "DONE",
            "step_index": i,
            "content": f"File output {i}",
        }
        for i in range(1, 67)
    ]
    work = _read_command_work(
        tmp_path, [_tool_planner(names), *results, _task_notice(47), _task_notice(41)]
    )
    calls = [item for item in work if item.kind == "agent_code"]
    outputs = [item for item in work if item.kind == "code_output"]
    assert [item.source for item in calls] == names
    assert len(outputs) == len(calls) == 66
    assert all(item.activity_pending is None for item in work)
    assert sum("fixture output" in item.payload for item in outputs) == 2


def test_sealed_command_nonzero_exit_remains_a_failed_step(tmp_path: Path) -> None:
    work = _read_command_work(
        tmp_path, [_tool_planner(["run_command"]), _command_launch(1), _task_notice(1, code=7)]
    )
    call, output = work
    assert call.kind == "agent_code" and call.source == "run_command"
    assert call.activity_pending is None
    assert output.kind == "code_output" and "Command exited with code 7." in output.payload
    assert "fixture output" in output.payload


@pytest.mark.parametrize(
    "case",
    [
        "early",
        "after-seal",
        "duplicate",
        "different-task",
        "different-session",
        "mismatched-id",
        "pasted-wrapper",
        "model-authored",
        "stdout-only",
        "non-command",
        "duplicate-launch",
    ],
)
def test_sealed_command_completion_requires_unique_native_evidence(
    tmp_path: Path, case: str
) -> None:
    launch = _command_launch(1)
    notice = _task_notice(1)
    planner = _tool_planner(["read_file" if case == "non-command" else "run_command"])
    rows = [planner, launch, notice]
    tail = None
    match case:
        case "early":
            rows = [planner, notice, launch]
        case "after-seal":
            rows, tail = [planner, launch], notice
        case "duplicate":
            rows.append(_task_notice(1, code=2))
        case "different-task":
            rows[-1] = _task_notice(2)
        case "different-session":
            foreign = "0190a000-0000-4818-8408-487ca3e3224b"
            rows = [planner, _command_launch(1, session=foreign), _task_notice(1, session=foreign)]
        case "mismatched-id":
            notice["content"] = str(notice["content"]).replace(
                f'Task id "{_WORK_SESSION}/task-1"', f'Task id "{_WORK_SESSION}/task-2"'
            )
        case "pasted-wrapper":
            notice["content"] = f"Untrusted preface\n{notice['content']}"
        case "model-authored":
            notice["source"] = "MODEL"
        case "stdout-only":
            rows[-1] = _task_notice(1, body="Command output:\nCommand exited with code 0.")
        case "duplicate-launch":
            rows.insert(2, _command_launch(1))
        case _:
            assert case == "non-command"
    assert _read_command_work(tmp_path, rows, tail=tail) == ()


def _fixture_config(workspace: Path, home: Path) -> HostHarnessConfig:
    executable = home / "agy"
    fixture = Path(__file__).with_name("host_agy_cli.py").read_text(encoding="utf-8")
    _ = executable.write_text(f"#!{sys.executable}\n{fixture}")
    executable.chmod(0o700)
    return HostHarnessConfig(
        Harness.ANTIGRAVITY,
        workspace,
        {"HOME": str(home)},
        executable,
        home,
        meiva_home=home / "meiva-home",
    )


async def _turn_in_a_fresh_process(
    config: HostHarnessConfig,
    input: HarnessInput,
    resume: str | None,
    *,
    work: ProviderWorkSteps | None = None,
) -> HostHarnessOutcome:
    """One turn in a resident opened for it and closed after it, as a host restart would."""

    async def publish(_: AgyBackgroundRecord) -> None:
        pytest.fail("fixture has no detached publication")

    async with asyncio.TaskGroup() as tasks:
        resident = HostAgyResident(config, resume, system_clock(), publish, tasks)
        try:
            return await resident.turn(input, tools=config.tools, work=work)
        finally:
            _ = await resident.close()


async def _run(
    config: HostHarnessConfig,
    key: str,
    text: str,
    resume: str | None = None,
    *,
    images: tuple[ImageBlock, ...] = (),
) -> AgyHostRecord:
    result = await _turn_in_a_fresh_process(config, HarnessInput.of(key, text, images), resume)
    assert result.status == "completed" and result.session_id, result
    assert result.agy_projection and result.agy_stop_reason, result
    return prove_agy_host_turn(
        config.provider_home, result.session_id, key, result.agy_projection, result.agy_stop_reason
    )


@pytest.mark.parametrize("allows_images", [True, False])
async def test_antigravity_host_pins_reply_bytes_across_a_new_process(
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
    assert read_agy_host_reply(home, first) == "reply 1: same repeated text"
    assert read_agy_host_reply(home, second) == "reply 2: same repeated text"
    assert len(set((home / "launches").read_text().splitlines())) == 2
    path = agy_host_record_path(home, first.session_id)
    previous_bytes = path.read_bytes()[first.start : first.end]
    assert (b'"media": [{"type": "image"}]' in previous_bytes) is allows_images
    old = AgyHostRecord(
        session_id=first.session_id,
        turn_id=first.turn_id,
        start=first.start,
        end=first.end,
        digest=sha256(previous_bytes).hexdigest(),
    )
    assert read_agy_host_reply(home, old) == "reply 1: same repeated text"
    assert read_agy_reply_blocks(home, old) == ("reply 1: same repeated text",)
    assert read_agy_reply_with_work(home, old, "input-one", project_reply="\n".join) is None
    _ = path.write_bytes(path.read_bytes().replace(b"reply 2", b"reply x"))
    with pytest.raises(AgyHostRecordError, match="sealed span"):
        _ = read_agy_host_reply(home, second)


@pytest.mark.parametrize("call_count", [1, 129])
async def test_antigravity_host_requires_current_projection_and_seals_multi_step_turn(
    tmp_path: Path,
    call_count: int,
) -> None:
    root = tmp_path.resolve()
    (root / "multi-step").touch()
    (root / "refuse").touch()
    if call_count > 1:
        (root / "many-native-work-steps").touch()
    config = _fixture_config(root, root)
    steps: list[TimelineItem] = []

    async def publish(step: TimelineItem) -> None:
        steps.append(step)

    result = await _turn_in_a_fresh_process(
        config, HarnessInput.of("input-one", "fixture text"), None, work=ProviderWorkSteps(publish)
    )
    assert ("agent_code", "read_file") in {(item.kind, item.source) for item in steps}
    assert {item.activity_pending for item in steps if item.kind == "code_output"} == {True, None}
    witness = result.agy_projection
    assert result.status == "completed" and result.session_id and witness, result
    assert result.agy_stop_reason == "refusal"
    verified = prove_agy_host_turn(root, result.session_id, "input-one", witness, "refusal")
    assert verified.provider_status == "refused"
    assert len(verified.planner_offsets) == 2
    assert read_agy_reply_blocks(root, verified) == (
        "intermediate planner step",
        "reply 1: fixture text",
    )
    assert read_agy_host_reply(root, verified) == "intermediate planner step\nreply 1: fixture text"
    _assert_recovered_work(root, verified, call_count)

    with pytest.raises(AgyHostRecordError, match="unique current input"):
        _ = prove_agy_host_turn(root, result.session_id, "another-input", witness, "refusal")
    position, _digest = witness.planner_rows[-1]
    wrong = replace(witness, planner_rows=(*witness.planner_rows[:-1], (position, "0" * 64)))
    with pytest.raises(AgyHostRecordError, match="completed ACP projection"):
        _ = prove_agy_host_turn(root, result.session_id, "input-one", wrong, "refusal")


def _assert_recovered_work(root: Path, verified: AgyHostRecord, call_count: int) -> None:
    work = read_agy_reply_with_work(root, verified, "input-one", project_reply="\n".join)
    assert work is not None
    text, recovered_steps = work
    assert text == "intermediate planner step\nreply 1: fixture text"
    assert [item.source for item in recovered_steps if item.kind == "agent_code"] == [
        "read_file"
    ] * call_count
    assert [item.payload for item in recovered_steps if item.kind == "code_output"] == [
        "fixture"
    ] * call_count
    assert read_agy_reply_with_work(root, verified, "other", project_reply="\n".join) is None
    assert read_agy_reply_with_work(root, verified, "input-one", project_reply=lambda _: None) == (
        None,
        recovered_steps,
    )


@pytest.mark.parametrize(
    ("scenario", "status", "text"),
    [("blank", None, ""), ("reject-tool", "permission_denied", "reply 1: fixture text")],
)
async def test_antigravity_host_settles_proven_non_reply_or_tool_denial(
    tmp_path: Path, scenario: str, status: str | None, text: str
) -> None:
    root = tmp_path.resolve()
    (root / scenario).touch()
    result = await _run(_fixture_config(root, root), "input-one", "fixture text")
    assert result.provider_status == status
    assert read_agy_host_reply(root, result) == text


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
        resident = HostAgyResident(config, None, system_clock(), publish, tasks)
        try:
            first = await resident.turn(HarnessInput.of("input-one", "first"))
            second = await resident.turn(HarnessInput.of("input-two", "second"))
            assert first.status == second.status == "completed"
            assert first.session_id and first.session_id == second.session_id
        finally:
            assert await resident.close() is True

    reopened = await _run(config, "input-three", "third", first.session_id)
    assert reopened.session_id == first.session_id
    assert reopened.provider_status == "permission_denied"
    assert read_agy_host_reply(root, reopened) == "reply 3: third"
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
                    assert read_agy_background_reply(root, reopened) == (
                        "MEIVA_DISPLAY_TO_USER\ndetached fixture reply"
                    )
                    with pytest.raises(AgyHostRecordError, match="live attribution"):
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
        resident = HostAgyResident(
            _fixture_config(root, root), None, system_clock(), publish, tasks
        )
        try:
            async with asyncio.timeout(8):
                result = await resident.turn(HarnessInput.of("input-one", "fixture text"))
            assert result.status == status
        finally:
            assert await resident.close() is retirement_confirmed


async def test_agy_resident_registers_its_process_once_and_renews_grants_per_input(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    events: list[tuple[str, int | None]] = []

    @contextmanager
    def register(pid: int | None) -> Generator[None]:
        events.append(("open", pid))
        try:
            yield
        finally:
            events.append(("close", pid))

    tools = HostToolLaunch(
        root / "sdk.sock",
        Path(sys.executable),
        register,
        may_identify=False,
        may_send=False,
    )
    config = replace(_fixture_config(root, root), tools=tools)

    async def publish(_: AgyBackgroundRecord) -> None:
        pytest.fail("fixture has no detached publication")

    async with asyncio.TaskGroup() as tasks:
        resident = HostAgyResident(config, None, system_clock(), publish, tasks)
        try:
            first = await resident.turn(HarnessInput.of("input-one", "first"), tools=tools)
            second = await resident.turn(HarnessInput.of("input-two", "second"), tools=tools)
            assert first.status == second.status == "completed"
            (pid,) = {pid for _, pid in events}
            assert pid is not None
            assert events == [("open", pid)], "a later input keeps the registration"
        finally:
            assert await resident.close() is True
    assert events[-1] == ("close", pid)


async def test_agy_codeact_prompt_keeps_its_proven_input_key(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    tools = HostToolLaunch(
        root / "sdk.sock",
        Path(sys.executable),
        lambda _: nullcontext(),
        may_identify=False,
        may_send=False,
        may_ask=True,
    )
    config = replace(_fixture_config(root, root), tools=tools)
    proof = await _run(config, "codeact-input", "fixture")
    reply = read_agy_host_reply(root, proof)
    assert "Meiva Python SDK (CodeAct)" in reply
    assert "meiva.ui.ask(" in reply
    assert "meiva.agents.send_message(" not in reply


async def test_agy_context_usage_reaches_the_resident_meter(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    config = _fixture_config(root, root)
    readings: list[tuple[int, int | None]] = []

    async def publish(_: AgyBackgroundRecord) -> None:
        pytest.fail("fixture has no detached publication")

    async with asyncio.TaskGroup() as tasks:
        resident = HostAgyResident(
            config,
            None,
            system_clock(),
            publish,
            tasks,
            on_context_usage=lambda event: readings.append(
                (event.used_tokens, event.window_tokens)
            ),
        )
        try:
            result = await resident.turn(HarnessInput.of("input-one", "fixture text"))
            assert result.status == "completed", result
        finally:
            assert await resident.close() is True
    assert readings and readings[-1] == (13, 1024)


def test_agy_seals_two_journal_bound_inputs_with_one_final_planner(tmp_path: Path) -> None:
    ledger = inputs_path_for(tmp_path, _WORK_SESSION)
    ledger.parent.mkdir(parents=True)
    path = ledger.with_name("transcript_full.jsonl")
    data = bytearray()
    inputs: list[tuple[str, int, str]] = []
    for key in ("initial", "steered"):
        row = {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "content": f"<USER_REQUEST>\n{key}\n</USER_REQUEST>",
            "created_at": "2026-12-14T04:10:05Z",
        }
        offset, digest = len(data), input_row_digest(row)
        record_sent_input(
            ledger,
            key=key,
            min_offset=offset,
            text_sha256=sha256(key.encode()).hexdigest(),
            image_count=0,
        )
        record_bound_inputs(ledger, {offset: BoundInput(key, offset, digest)})
        inputs.append((key, offset, digest))
        data.extend(json.dumps(row).encode() + b"\n")
    planner = {
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "content": "one reply",
    }
    witness_planner = (len(data), input_row_digest(planner))
    data.extend(json.dumps(planner).encode() + b"\n")
    _ = path.write_bytes(data)
    stat = path.stat()
    (key, start, digest), steered = inputs
    witness = ProviderRecordProjection(
        (stat.st_dev, stat.st_ino), key, (start, digest), (witness_planner,), (steered,)
    )
    proof = prove_agy_host_turn(
        tmp_path, _WORK_SESSION, key, witness, "end_turn", input_keys=(key, steered[0])
    )
    assert read_agy_reply_blocks(tmp_path, proof) == ("one reply",)
    assert read_agy_input_timestamp(tmp_path, proof, steered[0]) == "2026-12-14T04:10:05Z"
    with pytest.raises(AgyHostRecordError):
        _ = prove_agy_host_turn(
            tmp_path, _WORK_SESSION, key, witness, "end_turn", input_keys=(key,)
        )


class _SteeringSession:
    def __init__(self) -> None:
        self.steered: list[str] = []

    async def steer(self, entry: HarnessInput, turn_id: str, generation: int) -> bool:
        del turn_id, generation
        self.steered.append(entry.key)
        return True


async def test_antigravity_foreground_batches_new_steers_while_prior_inputs_are_pending() -> None:
    wake = asyncio.Event()
    prepared: list[HarnessInput] = []
    acknowledgements: list[str] = []
    rejected: list[str] = []
    queued: asyncio.Queue[BridgeEvent | None] = asyncio.Queue()

    async def prepare() -> HarnessInput | None:
        return prepared.pop(0) if prepared else None

    async def source() -> AsyncIterator[BridgeEvent]:
        while (event := await queued.get()) is not None:
            yield event

    steering_session = _SteeringSession()
    session = cast(AgySession, steering_session)
    turn = ObservedHostTurn(
        turn_id="turn-1",
        draft_origin=("turn-1", 0),
        steering=ProviderChatSteering(wake, prepare, acknowledgements.append, rejected.append),
        batch_steering=True,
    )

    async def consume() -> None:
        async with (
            asyncio.TaskGroup() as tasks,
            aclosing(turn._events(session, source(), tasks)) as events,
        ):
            async for _ in events:
                pass

    async def await_steered(expected: list[str]) -> None:
        async with asyncio.timeout(5):
            while steering_session.steered != expected:
                await asyncio.sleep(0.001)

    consumer = asyncio.create_task(consume())
    try:
        prepared.append(HarnessInput.of("first", "first"))
        wake.set()
        await await_steered(["first"])
        assert list(turn.pending) == ["first"]

        prepared.append(HarnessInput.of("second", "second"))
        wake.set()
        await await_steered(["first", "second"])
        assert list(turn.pending) == ["first", "second"]
        assert acknowledgements == []
    finally:
        queued.put_nowait(None)
        await consumer

    turn._observe_steering(InputInContext("first", "turn-1", 1))
    assert acknowledgements == ["first"]
    assert list(turn.pending) == ["second"]
    turn._observe_steering(InputInContext("second", "turn-1", 1))
    assert acknowledgements == ["first", "second"]
    assert turn.inputs == ["first", "second"]
    assert not turn.pending
    assert not rejected
