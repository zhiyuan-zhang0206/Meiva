from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    InputInContext,
    InputLost,
    InputReceived,
    InputRejected,
    SessionFailed,
    ToolResult,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
    Usage,
)
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.tests.support import release_timer, start
from base.lm.harness.antigravity.transcript.input_store import load_ledger, text_sha256
from base.lm.harness.delivery import (
    AudioBlock,
    FileBlock,
    HarnessInput,
    ImageBlock,
    TextBlock,
    VideoBlock,
)
from base.lm.harness.process import PsutilChildProbe
from base.lm.harness.session import InputsNotWrittenError, SessionClosedError


async def test_one_prompt_preserves_ordered_text_and_images(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    image = ImageBlock("image/png", "YQ==")
    try:
        await harness.session.deliver(
            [HarnessInput("one", (TextBlock("look"), image, TextBlock("tail")))]
        )
        done = await harness.wait_for_type(TurnCompleted)
        [prompt] = harness.prompts()
        params = prompt["params"]
        assert is_object_dict(params)
        assert params["prompt"] == [
            {"type": "text", "text": "look"},
            {"type": "image", "mimeType": "image/png", "data": "YQ=="},
            {"type": "text", "text": "tail"},
        ]
        assert done.text == "OK" and done.usage == Usage(40, 3, 0, 30)
    finally:
        await harness.stop()


def _assert_tool_result(events: list[ArpEvent], turn_id: str, tool_id: str, text: str) -> None:
    call = next(e for e in events if isinstance(e, ToolUse) and e.tool_use_id == tool_id)
    assert ToolResult(turn_id, tool_id, False, text, block=call.block) in events


@pytest.mark.parametrize("extra_args", [(), ("--test-early-hub",)])
async def test_cancel_keeps_process_and_next_turn_works(
    tmp_path: Path, extra_args: tuple[str, ...]
) -> None:
    harness = await start(tmp_path, extra_args=extra_args)
    try:
        await harness.session.deliver([HarnessInput.of("timer", "background")])
        _ = await harness.wait_for_type(TurnCompleted)
        pid = harness.session.cli_pid
        await harness.session.deliver([HarnessInput.of("hold", "hold")])
        tool = await harness.wait_for_type(ToolUse, lambda e: e.tool_use_id == "tool-1")
        if extra_args:
            await release_timer(harness)
        report = await harness.session.interrupt(turn_id=tool.turn_id)
        assert report.cli_alive and report.cli_pid == pid and report.settled
        cancel = [frame for frame in harness.frames() if frame.get("method") == "session/cancel"]
        assert cancel == [
            {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "conv-acp"}}
        ]
        cancelled = await harness.wait_for_type(
            TurnCompleted, lambda event: event.turn_id == tool.turn_id
        )
        assert cancelled.interrupted
        await release_timer(harness)
        harness.release()
        await harness.wait_for_marker("collision-receipt-read")
        await harness.session.deliver([HarnessInput.of("next", "after-cancel")])
        done = await harness.wait_for_type(TurnCompleted, lambda e: e.text == "OK")
        assert done.text == "OK" and harness.session.cli_pid == pid
        assert [
            event
            for event in harness.events
            if isinstance(event, ToolResult) and event.tool_use_id != "timer"
        ] == [
            ToolResult(
                tool.turn_id, "tool-1", is_error=True, content="Cancelled", block=tool.block
            ),
            ToolResult(done.turn_id, "tool-2", is_error=False, content=""),
        ]
    finally:
        await harness.stop()


async def test_permission_rejection_is_a_failed_tool_and_turn(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("permission", "permission")])
        done = await harness.wait_for_type(TurnCompleted)
        assert done.is_error and done.permission_denials == ("Run command",)
        assert ToolResult(done.turn_id, "denied", True, "") in harness.events
    finally:
        await harness.stop()


async def test_jsonrpc_error_faults_only_its_turn(tmp_path: Path) -> None:
    harness = await start(tmp_path)
    try:
        await harness.session.deliver([HarnessInput.of("first", "broken")])
        fault = await harness.wait_for_type(TurnFaulted)
        assert "provider error" in fault.error
        await harness.session.deliver([HarnessInput.of("next", "next")])
        assert (await harness.wait_for_type(TurnCompleted)).text == "OK"
    finally:
        await harness.stop()


@pytest.mark.parametrize("cancel_while_blocked", [False, True])
async def test_large_steer_to_peer_that_stops_reading_retires_the_generation(
    tmp_path: Path, cancel_while_blocked: bool
) -> None:
    harness = await start(
        tmp_path,
        cancel_seconds=0.1,
        write_seconds=3.0 if cancel_while_blocked else 0.1,
        extra_args=("--test-child",),
    )
    try:
        await harness.session.deliver([HarnessInput.of("first", "hold-no-stdin")])
        tool = await harness.wait_for_type(ToolUse)
        image = ImageBlock("image/png", base64.b64encode(b"x" * (2 * 1024**2)).decode())
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:

            async def send_batch() -> None:
                with pytest.raises(InputsNotWrittenError) as failure:
                    await harness.session.deliver(
                        [
                            HarnessInput.of("large", "steer", [image]),
                            HarnessInput.of("tail", "never written"),
                        ]
                    )
                assert failure.value.keys == {"tail"}

            sending = tasks.create_task(send_batch())
            _ = await harness.wait_for_type(InputReceived, lambda e: e.key == "large")
            assert not sending.done()
            if cancel_while_blocked:
                report = await harness.session.interrupt(turn_id=tool.turn_id)
                assert report.cli_alive is False and report.settled is None
        failure = await harness.wait_for_type(SessionFailed)
        assert (
            "cancel unconfirmed" if cancel_while_blocked else "prompt write failed"
        ) in failure.error
        assert not any(
            isinstance(e, (InputRejected, InputLost)) and e.key == "large" for e in harness.events
        )
        _ = await harness.wait_for_type(InputRejected, lambda e: e.key == "tail")
        await harness.stop()
        assert not PsutilChildProbe().is_alive(int((tmp_path / "child.pid").read_text()))
    finally:
        await harness.stop()


async def test_cancel_timeout_with_responsive_stdin_retires_the_generation(tmp_path: Path) -> None:
    harness = await start(
        tmp_path, cancel_seconds=0.1, extra_args=("--test-ignore-cancel", "--test-child")
    )
    try:
        await harness.session.deliver([HarnessInput.of("first", "hold")])
        tool = await harness.wait_for_type(ToolUse)
        report = await harness.session.interrupt(turn_id=tool.turn_id)
        assert report.cli_alive is False and report.settled is None
        assert harness.session.active_turn_id is None
        assert not PsutilChildProbe().is_alive(int((tmp_path / "child.pid").read_text()))
        await harness.wait_for_method("session/cancel")
        await harness.session.deliver([HarnessInput.of("next", "next")])
        reply = await harness.wait_for_type(TurnCompleted)
        assert reply.text == "OK" and reply.generation == 2
    finally:
        await harness.stop()


async def test_root_exit_with_inherited_stdout_does_not_strand_the_reader(tmp_path: Path) -> None:
    harness = await start(tmp_path, cancel_seconds=0.2, extra_args=("--test-child",))
    try:
        await harness.session.deliver([HarnessInput.of("first", "eof")])
        _ = await harness.wait_for_type(SessionFailed)
        await harness.session.deliver([HarnessInput.of("next", "next")])
        done = await harness.wait_for_type(TurnCompleted)
        assert done.text == "OK" and done.generation == 2
        assert not PsutilChildProbe().is_alive(int((tmp_path / "child.pid").read_text()))
    finally:
        await harness.stop()


async def test_close_wakes_the_first_delivery_waiting_on_reopen(tmp_path: Path) -> None:
    harness = await start(tmp_path, extra_args=("--test-stall-load",), cancel_seconds=0.1)
    try:
        await harness.session.deliver([HarnessInput.of("eof", "eof")])
        _ = await harness.wait_for_type(SessionFailed)
        sending = asyncio.create_task(harness.session.deliver([HarnessInput.of("reopen", "next")]))
        await harness.wait_for_method("session/load")
        assert not sending.done()
        await harness.stop()
        with pytest.raises(SessionClosedError, match="session is closed"):
            await asyncio.wait_for(sending, timeout=2)
        _ = await harness.wait_for_type(InputRejected, lambda e: e.key == "reopen")
    finally:
        await harness.stop()


async def test_multimodal_prompt_delivers_all_media_blocks_and_binds_ledger(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path, extra_args=("--test-multimodal",))
    image = ImageBlock("image/png", "YQ==")
    audio = AudioBlock("audio/wav", "Yg==")
    video = VideoBlock("video/mp4", "Yw==", uri="file:///ws/demo.mp4")
    pdf = FileBlock("application/pdf", "ZA==", uri="file:///ws/spec.pdf")
    try:
        await harness.session.deliver(
            [HarnessInput("multi", (TextBlock("inspect"), image, audio, video, pdf))]
        )
        in_context = await harness.wait_for_type(InputInContext, lambda e: e.key == "multi")
        done = await harness.wait_for_type(TurnCompleted)
        assert in_context.turn_id == done.turn_id
        [prompt] = harness.prompts()
        params = prompt["params"]
        assert is_object_dict(params)
        assert params["prompt"] == [
            {"type": "text", "text": "inspect"},
            {"type": "image", "mimeType": "image/png", "data": "YQ=="},
            {"type": "audio", "mimeType": "audio/wav", "data": "Yg=="},
            {
                "type": "resource",
                "resource": {
                    "uri": "file:///ws/demo.mp4",
                    "mimeType": "video/mp4",
                    "blob": "Yw==",
                },
            },
            {
                "type": "resource",
                "resource": {
                    "uri": "file:///ws/spec.pdf",
                    "mimeType": "application/pdf",
                    "blob": "ZA==",
                },
            },
        ]
        ledger = load_ledger(
            harness.home
            / ".gemini/antigravity-cli/brain/conv-acp/.system_generated/logs/meiva-inputs.jsonl"
        )
        assert [(s.key, s.text_sha256, s.image_count, s.media_count) for s in ledger.sent] == [
            ("multi", text_sha256("inspect"), 1, 4)
        ]
        assert ledger.bound == {0: "multi"}
    finally:
        await harness.stop()


@pytest.mark.parametrize(
    "block",
    [
        AudioBlock("audio/mpeg", "Yg=="),
        VideoBlock("video/webm", "Yw==", uri="file:///ws/clip.webm"),
        FileBlock("application/pdf", "ZA==", uri="file:///ws/doc.pdf"),
    ],
)
async def test_media_only_multimodal_prompt_reaches_in_context(
    tmp_path: Path, block: AudioBlock | VideoBlock | FileBlock
) -> None:
    harness = await start(tmp_path, extra_args=("--test-multimodal",))
    try:
        await harness.session.deliver([HarnessInput("media-only", (block,))])
        in_context = await harness.wait_for_type(InputInContext, lambda e: e.key == "media-only")
        done = await harness.wait_for_type(TurnCompleted)
        assert in_context.turn_id == done.turn_id
        ledger = load_ledger(
            harness.home
            / ".gemini/antigravity-cli/brain/conv-acp/.system_generated/logs/meiva-inputs.jsonl"
        )
        assert [(s.key, s.text_sha256, s.image_count, s.media_count) for s in ledger.sent] == [
            ("media-only", text_sha256(""), 0, 1)
        ]
        assert ledger.bound == {0: "media-only"}
    finally:
        await harness.stop()


async def test_legacy_server_falls_back_to_uri_note_for_unsupported_media(
    tmp_path: Path,
) -> None:
    harness = await start(tmp_path)
    pdf = FileBlock("application/pdf", "ZA==", uri="file:///ws/spec.pdf")
    try:
        await harness.session.deliver([HarnessInput("fallback", (TextBlock("read"), pdf))])
        _ = await harness.wait_for_type(InputInContext, lambda e: e.key == "fallback")
        _ = await harness.wait_for_type(TurnCompleted)
        [prompt] = harness.prompts()
        params = prompt["params"]
        assert is_object_dict(params)
        assert params["prompt"] == [
            {"type": "text", "text": "read"},
            {
                "type": "text",
                "text": "[Unsupported file attachment omitted (application/pdf): file:///ws/spec.pdf]",
            },
        ]
    finally:
        await harness.stop()


@pytest.mark.parametrize("steer", [False, True])
async def test_an_input_the_cli_cannot_take_is_rejected_and_the_session_goes_on(
    tmp_path: Path, steer: bool
) -> None:
    harness = await start(tmp_path)
    session = harness.session
    refused = HarnessInput("refused", (FileBlock("application/pdf", "ZA=="),))
    try:
        pid = session.cli_pid
        if steer:
            await session.deliver([HarnessInput.of("first", "hold")])
            started = await harness.wait_for_type(TurnStarted)
            command = SteerCommand(refused, started.turn_id, session.generation)
            assert not await session.steer(command)
        await session.deliver([refused])
        rejected = await harness.wait_for_type(InputRejected, lambda e: e.key == "refused")
        assert "file-only prompt" in rejected.reason
        await session.deliver([HarnessInput.of("next", "steer" if steer else "next")])
        harness.release()
        done = await harness.wait_for_type(TurnCompleted)
        assert not done.is_error and session.cli_pid == pid
        assert not any(isinstance(event, SessionFailed) for event in harness.events)
    finally:
        await harness.stop()


async def test_embedded_context_only_server_sends_audio_as_resource(tmp_path: Path) -> None:
    caps = '--test-prompt-caps={"image":true,"audio":false,"embeddedContext":true}'
    harness = await start(tmp_path, extra_args=(caps,))
    try:
        await harness.session.deliver(
            [HarnessInput("aud", (AudioBlock("audio/wav", "Yg==", uri="file:///ws/a.wav"),))]
        )
        _ = await harness.wait_for_type(InputInContext, lambda e: e.key == "aud")
        _ = await harness.wait_for_type(TurnCompleted)
        [prompt] = harness.prompts()
        params = prompt["params"]
        assert is_object_dict(params)
        assert params["prompt"] == [
            {
                "type": "resource",
                "resource": {"uri": "file:///ws/a.wav", "mimeType": "audio/wav", "blob": "Yg=="},
            }
        ]
    finally:
        await harness.stop()
