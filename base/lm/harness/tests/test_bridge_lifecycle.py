from __future__ import annotations

import asyncio
import os
import random
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

import pytest

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import clock_over, system_clock
from base.clock.tests.manual_timers import ManualTimers
from base.lm.harness import (
    FileSessionRegistry,
    Handoff,
    HarnessBridge,
    HarnessClosedError,
    HarnessInput,
    HarnessNotDeliveredError,
    HarnessTurnFaultedError,
)
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.cancel import CancelReport, ProcessObservation
from base.lm.harness.claude import BridgeConfig
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.tests.fake_sdk import (
    AssistantMessage,
    Block,
    Emit,
    FakeSDK,
    Finish,
    ResultMessage,
    Say,
    ScriptedProbe,
    TextBlock,
)
from base.lm.harness.codex import CodexConfig
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.codex.tests.fake_app_server import FakeAppServer
from base.lm.harness.registration import RegistrationStore, SecureRandom
from base.lm.harness.tests.bridge_support import run_turn
from base.lm.harness.tests.test_bridge import FakeSession, make_bridge
from base.native_process.runtime_incarnation import StopTarget


async def until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


class _StopSession(FakeSession):
    latest_turn_id: str = "stop-turn"
    reported_turn_id: str = "stop-turn"

    async def interrupt(self, *, turn_id: str | None = None) -> CancelReport:
        assert turn_id == self.latest_turn_id
        return CancelReport(
            turn_id=self.reported_turn_id,
            interrupt_ms=1.0,
            settled=False,
            observed=(),
            remaining=(ProcessObservation(pid=42, command=""),),
            waited_ms=2.0,
            cli_pid=None,
            cli_alive=True,
        )


@pytest.mark.parametrize("replacement", ["generation", "session", "turn"])
async def test_late_stop_residue_cannot_retire_another_target(replacement: str) -> None:
    session = _StopSession()
    bridge = make_bridge(session)
    _ = await bridge.ensure()
    try:
        old = StopTarget(session.generation, session.session_id, session.latest_turn_id)
        assert await bridge.interrupt_target(old) is not None
        if replacement == "generation":
            session.generation += 1
        elif replacement == "session":
            session.session_id = "session-2"
        else:
            session.latest_turn_id = "next-turn"
        await bridge.retire_stop_target(old, "late tool cleanup")
        assert not session.closed
        current = StopTarget(session.generation, session.session_id, session.latest_turn_id)
        await bridge.retire_stop_target(current, "current tool cleanup")
        assert session.close_reason == "current tool cleanup"
    finally:
        await bridge.close()


async def test_stop_does_not_return_a_report_for_another_turn() -> None:
    session = _StopSession()
    session.reported_turn_id = "different-turn"
    bridge = make_bridge(session)
    _ = await bridge.ensure()
    try:
        target = StopTarget(session.generation, session.session_id, session.latest_turn_id)
        assert await bridge.interrupt_target(target) is None
    finally:
        await bridge.close()


def handoff(tmp_path: Path) -> Handoff:
    return Handoff(
        agent_id=7,
        instruction="Acknowledge only.",
        machine="test",
        workspace=tmp_path,
        home=tmp_path / "home",
    )


@pytest.mark.parametrize("disconnect", [False, True])
async def test_codex_cancel_waits_for_matching_terminal_or_session_failure(
    tmp_path: Path, disconnect: bool
) -> None:
    server = FakeAppServer(pid=None)
    session = CodexSession(
        CodexConfig(cwd=tmp_path),
        environ={},
        transport=server,
        binding=SessionBinding(),
        clock=system_clock(),
    )
    bridge = HarnessBridge(
        Harness.CODEX,
        7,
        lambda _: session,
        handoff=handoff(tmp_path),
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )
    task = asyncio.create_task(run_turn(bridge, "user work", key="inbound-1"))
    try:
        await until(lambda: len(server.turn_ids) == 1)
        await bridge.interrupt()
        assert not task.done()
        server.emit(
            "turn/completed",
            {"threadId": server.thread_id, "turn": {"id": "other-work", "status": "interrupted"}},
        )
        assert not task.done()
        if disconnect:
            await server.close()
            with pytest.raises(HarnessClosedError, match="session failed"):
                await asyncio.wait_for(task, timeout=2)
            assert bridge.session_id is None
        else:
            server.complete(status="interrupted")
            assert (await asyncio.wait_for(task, timeout=2)).interrupted
            assert not server.closed
            assert bridge.session_id == session.session_id
        assert len(server.params_for("turn/start")) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await bridge.close()


async def test_a_quiet_turn_keeps_its_attachment_after_the_original_expiry(tmp_path: Path) -> None:
    store = RegistrationStore(tmp_path / "registrations")
    timers = ManualTimers()
    clock = clock_over(timers)
    server = FakeAppServer(pid=None)
    session = CodexSession(
        CodexConfig(cwd=tmp_path),
        environ={},
        transport=server,
        binding=SessionBinding(),
        clock=clock,
    )
    bridge = HarnessBridge(
        Harness.CODEX,
        7,
        lambda _: session,
        registrations=store,
        registration_ttl_seconds=3600,
        clock=clock,
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )

    turn = asyncio.create_task(run_turn(bridge, "wait quietly", key="inbound-1"))
    try:
        await until(lambda: bool(server.turn_ids))
        first = store.read(7)
        assert first is not None
        expiry = datetime.fromisoformat(first.expires_at)
        await until(lambda: timers.now() > expiry)

        assert not turn.done()
        assert store.sweep(now=timers.now()) == []
        renewed = store.read(7)
        assert renewed is not None
        assert renewed.created_at == first.created_at
        assert renewed.handle_sha256 == first.handle_sha256
        assert renewed.external_session_id == first.external_session_id == session.session_id
        server.complete()
        assert not (await asyncio.wait_for(turn, timeout=2)).is_error
    finally:
        _ = turn.cancel()
        _ = await asyncio.gather(turn, return_exceptions=True)
        await bridge.close()
    assert store.read(7) is None


async def test_confirmed_failed_first_turn_leaves_the_session_reusable(tmp_path: Path) -> None:
    sdk = FakeSDK(
        [
            [Emit(ResultMessage(is_error=True, subtype="error_during_execution"))],
            [Say("next turn")],
        ]
    )
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={},
        sdk=sdk,
        probe=ScriptedProbe(),
        binding=SessionBinding(),
        clock=system_clock(),
    )
    bridge = HarnessBridge(
        Harness.CLAUDE_CODE,
        7,
        lambda _: session,
        handoff=handoff(tmp_path),
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )
    try:
        with pytest.raises(HarnessTurnFaultedError, match="failed"):
            await asyncio.wait_for(run_turn(bridge, "user work", key="inbound-1"), timeout=2)
        assert sdk.clients[0].queries == [f"{handoff(tmp_path).render().strip()}\n\nuser work"]
        assert not sdk.clients[0].disconnected
        followup = await run_turn(bridge, "follow up", key="inbound-2")
        assert followup.text == "next turn"
        assert len(sdk.clients) == 1
        assert sdk.clients[0].queries[-1] == "follow up"
    finally:
        await bridge.close()


class StartingServer(FakeAppServer):
    def __init__(self) -> None:
        super().__init__(pid=None)
        self.starting = asyncio.Event()
        self.allow_start = asyncio.Event()

    async def request(
        self, method: str, params: Mapping[str, object], *, timeout: float | None = None
    ) -> dict[str, object]:
        if method == "turn/start":
            self.starting.set()
            await self.allow_start.wait()
        result = await super().request(method, params, timeout=timeout)
        if method == "turn/interrupt":
            self.complete(status="interrupted")
        return result


async def test_cancel_waits_for_codex_provider_id(
    tmp_path: Path,
) -> None:
    server = StartingServer()
    session = CodexSession(
        CodexConfig(cwd=tmp_path),
        environ={},
        transport=server,
        binding=SessionBinding(),
        clock=system_clock(),
    )
    bridge = HarnessBridge(
        Harness.CODEX,
        7,
        lambda _: session,
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )
    task = asyncio.create_task(run_turn(bridge, "user work", key="inbound-1"))
    try:
        await asyncio.wait_for(server.starting.wait(), timeout=2)
        cancel = asyncio.create_task(bridge.interrupt())
        await asyncio.sleep(0)
        assert not cancel.done()
        assert not server.params_for("turn/interrupt")
        server.allow_start.set()
        await asyncio.wait_for(cancel, timeout=2)
        assert server.params_for("turn/interrupt") == [
            {"threadId": server.thread_id, "turnId": server.turn_ids[0]}
        ]
        assert (await asyncio.wait_for(task, timeout=2)).interrupted
        assert not server.closed
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await bridge.close()


async def test_interrupt_error_leaves_foreground_running(tmp_path: Path) -> None:
    server = FakeAppServer(pid=None)
    session = CodexSession(
        CodexConfig(cwd=tmp_path),
        environ={},
        transport=server,
        binding=SessionBinding(),
        clock=system_clock(),
    )
    bridge = HarnessBridge(
        Harness.CODEX,
        7,
        lambda _: session,
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )
    task = asyncio.create_task(run_turn(bridge, "user work", key="inbound-1"))
    try:
        await until(lambda: bool(server.turn_ids))

        def fail() -> None:
            raise RuntimeError("interrupt connection failed")

        server.on_interrupt = fail
        with pytest.raises(RuntimeError, match="interrupt connection failed"):
            await bridge.interrupt()
        assert not task.done()
        assert not server.closed
        server.complete()
        assert not (await asyncio.wait_for(task, timeout=2)).interrupted
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await bridge.close()


async def test_observed_process_residue_blocks_subsequent_sessions(tmp_path: Path) -> None:
    sdk = FakeSDK([[Say("done")]])
    probe = ScriptedProbe()
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path, cancel_settle_seconds=0),
        environ={},
        sdk=sdk,
        probe=probe,
        binding=SessionBinding(),
        clock=system_clock(),
    )
    bridge = HarnessBridge(
        Harness.CLAUDE_CODE,
        7,
        lambda _: session,
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )
    await run_turn(bridge, "work", key="inbound-1")
    probe.spawn(5150, "sleep 40")
    with pytest.raises(RuntimeError, match=r"process.*running"):
        await bridge.close()
    with pytest.raises(HarnessClosedError, match="previous harness session could not close"):
        await run_turn(bridge, "next", key="inbound-2")
    with pytest.raises(HarnessClosedError, match="previous harness session could not close"):
        await bridge.close()
    assert len(sdk.clients) == 1


async def test_claude_cancel_during_first_turn_keeps_the_handoff_and_the_session(
    tmp_path: Path,
) -> None:
    sdk = FakeSDK([[Block()], [Say("next reply")]])
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={},
        sdk=sdk,
        probe=ScriptedProbe(),
        binding=SessionBinding(),
        clock=system_clock(),
    )
    bridge = HarnessBridge(
        Harness.CLAUDE_CODE,
        7,
        lambda _: session,
        handoff=handoff(tmp_path),
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )
    task = asyncio.create_task(run_turn(bridge, "user work", key="inbound-1"))
    try:
        await until(lambda: bool(sdk.clients and sdk.clients[0].queries))
        await asyncio.sleep(0.05)
        await bridge.interrupt()
        assert (await asyncio.wait_for(task, timeout=2)).interrupted
        assert sdk.clients[0].queries == [f"{handoff(tmp_path).render().strip()}\n\nuser work"]
        assert not sdk.clients[0].disconnected
        assert bridge.session_id == session.session_id
        assert (await run_turn(bridge, "next", key="inbound-2")).text == "next reply"
        assert len(sdk.clients) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await bridge.close()


async def test_claude_synthetic_auth_failure_retires_subprocess_and_next_turn_recovers(
    tmp_path: Path,
) -> None:
    auth_text = (
        "Failed to authenticate: this login reached its time limit and cannot be renewed. "
        "Run `claude auth login` to sign in again..."
    )
    sdk = FakeSDK(
        [
            [
                Emit(
                    AssistantMessage(
                        model="<synthetic>",
                        error="authentication_failed",
                        stop_reason="stop_sequence",
                        isApiErrorMessage=True,
                        content=[TextBlock(text=auth_text)],
                    )
                ),
                Finish(
                    ResultMessage(
                        subtype="success",
                        is_error=True,
                        stop_reason="stop_sequence",
                        errors=[],
                    )
                ),
            ],
            [Say("recovered after keychain refresh")],
        ]
    )
    registry = FileSessionRegistry(tmp_path / "sessions")
    store = RegistrationStore(tmp_path / "registrations")

    def new_session(_handle: str) -> ClaudeSession:
        return ClaudeSession(
            BridgeConfig(cwd=tmp_path),
            environ={},
            sdk=sdk,
            probe=ScriptedProbe(),
            binding=SessionBinding(agent_id=7, registry=registry),
            clock=system_clock(),
        )

    bridge = HarnessBridge(
        Harness.CLAUDE_CODE,
        7,
        new_session,
        handoff=handoff(tmp_path),
        registrations=store,
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )
    try:
        with pytest.raises(HarnessTurnFaultedError) as raised:
            await asyncio.wait_for(run_turn(bridge, "user work", key="inbound-1"), timeout=2)

        assert raised.value.retire_session is True
        message = str(raised.value)
        assert "authentication_failed" in message
        assert auth_text in message
        assert "gave no error detail" not in message
        assert sdk.clients[0].disconnected is True, (
            "stale claude subprocess must be destroyed immediately on authentication_failed"
        )
        assert bridge.session_id is None
        assert store.read(7) is None

        recovered = await asyncio.wait_for(
            run_turn(bridge, "after refresh", key="inbound-2"), timeout=2
        )
        assert recovered.text == "recovered after keychain refresh"
        assert len(sdk.clients) == 2, "next wake must spawn a fresh claude subprocess"
        assert sdk.clients[1].options.resume == "session-1"
    finally:
        await bridge.close()


async def test_auth_observation_holds_submit_until_the_retirement_owner_acts(
    tmp_path: Path,
) -> None:
    sdk = FakeSDK(
        [
            [Finish(ResultMessage(subtype="success", is_error=True, api_error_status=401))],
            [Say("replacement must stay unused")],
        ]
    )

    def new_session(_handle: str) -> ClaudeSession:
        return ClaudeSession(
            BridgeConfig(cwd=tmp_path),
            environ={},
            sdk=sdk,
            probe=ScriptedProbe(),
            binding=SessionBinding(),
            clock=system_clock(),
        )

    bridge = HarnessBridge(
        Harness.CLAUDE_CODE,
        7,
        new_session,
        timestamp_prefix=lambda: "",
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
    )
    subscription = await bridge.subscribe()
    try:
        await bridge.deliver([HarnessInput.of("original", "original input")])
        await until(lambda: bridge.auth_retirement_pending)
        with pytest.raises(HarnessNotDeliveredError, match="authentication failed"):
            await bridge.deliver(
                [HarnessInput.of("later", "late input while retirement is pending")]
            )
        successor = await bridge.subscribe()
        successor.close()
        assert len(sdk.clients) == 1
        assert len(sdk.clients[0].queries) == 1
        assert not sdk.clients[0].disconnected
    finally:
        subscription.close()
        await bridge.retire("retirement owner committed")
        await bridge.close()


async def test_claude_synthetic_non_auth_error_keeps_session_reusable_with_detail(
    tmp_path: Path,
) -> None:
    sdk = FakeSDK(
        [
            [
                Emit(
                    AssistantMessage(
                        model="<synthetic>",
                        error="rate_limit",
                        stop_reason="stop_sequence",
                        isApiErrorMessage=True,
                        content=[TextBlock(text="Rate limit exceeded; retry shortly.")],
                    )
                ),
                Finish(
                    ResultMessage(
                        subtype="success",
                        is_error=True,
                        stop_reason="stop_sequence",
                        errors=[],
                    )
                ),
            ],
            [Say("next turn")],
        ]
    )
    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path),
        environ={},
        sdk=sdk,
        probe=ScriptedProbe(),
        binding=SessionBinding(),
        clock=system_clock(),
    )
    bridge = HarnessBridge(
        Harness.CLAUDE_CODE,
        7,
        lambda _: session,
        handoff=handoff(tmp_path),
        registration_ttl_seconds=3600,
        clock=system_clock(),
        handle_rng=SecureRandom(random.SystemRandom()),
        controller_pid=os.getpid(),
        timestamp_prefix=lambda: "",
    )
    try:
        with pytest.raises(HarnessTurnFaultedError, match="rate_limit") as raised:
            await asyncio.wait_for(run_turn(bridge, "user work", key="inbound-1"), timeout=2)
        assert raised.value.retire_session is False
        assert "Rate limit exceeded; retry shortly." in str(raised.value)
        assert sdk.clients[0].disconnected is False
        followup = await asyncio.wait_for(run_turn(bridge, "follow up", key="inbound-2"), timeout=2)
        assert followup.text == "next turn"
        assert len(sdk.clients) == 1
    finally:
        await bridge.close()
