"""The lifecycle and shell capability rows: principal rules, grants and transport results."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import TimelinePageV4
from base.native_process.ownership import OwnedProcess
from meiva.support.host_sdk import (
    AllocateShellSession,
    BackgroundShellCompleted,
    CompleteBackgroundShell,
    HostSDKRefusal,
    ListShellSessions,
    ReadSelfTimeline,
    ReleaseShellSession,
    RenewShellSession,
    RestartQueued,
    RestartSelf,
    SelfRestartOverlay,
    SelfTimelineRead,
    ShellSessionAllocated,
    ShellSessionReleased,
    ShellSessionRenewed,
    ShellSessionsListed,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities import sdk_routes
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    AgentSdkBinding,
    ScheduleProcessCaller,
    ShellCompletionSdkBinding,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.callers import (
    AgentCaller,
    DetachedShellCaller,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.lifecycle_capability import (
    LifecycleAccess,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_process import (
    ScheduleProcess,
)

from .service_fixture import ALIASES, GRANDCHILD, ROOT, capability_host


class _FakeShells:
    def __init__(self) -> None:
        self.allocated: list[tuple[UUID, object, int | None, Path | None]] = []
        self.completed: list[tuple[object, ...]] = []
        self.released: list[int] = []
        self._expires = datetime(2026, 12, 17, 12, 30, tzinfo=UTC)

    def allocate(
        self,
        agent: UUID,
        request: AllocateShellSession,
        *,
        alias: int | None = None,
        workspace: Path | None = None,
    ) -> ShellSessionAllocated:
        self.allocated.append((agent, request, alias, workspace))
        return ShellSessionAllocated(
            session_id=0,
            pty_name=f"pty-{request.label or 'shell'}",
            pty_socket=Path("/run/pty.sock"),
            expires_at=self._expires,
        )

    def renew(self, agent: UUID, request: RenewShellSession) -> ShellSessionRenewed:
        del agent, request
        return ShellSessionRenewed(previous_expires_at=self._expires, expires_at=self._expires)

    def release(self, agent: UUID, session_id: int) -> None:
        del agent
        self.released.append(session_id)

    def list_active(self, agent: UUID) -> ShellSessionsListed:
        del agent
        return ShellSessionsListed(sessions=(), pty_socket=Path("/run/pty.sock"))

    def complete_background(
        self,
        agent: UUID,
        session_id: int,
        exit_code: int,
        *,
        completion_token: str | None = None,
        verify_token: bool = False,
        timed_out: bool = False,
    ) -> bool:
        self.completed.append(
            (agent, session_id, exit_code, completion_token, verify_token, timed_out)
        )
        return True


def _agent_caller(disabled: tuple[str, ...] = ()) -> AgentCaller:
    return AgentCaller(
        GRANDCHILD,
        lambda name: name not in disabled,
        lambda: None,
        lambda _conn: None,
        nullcontext,
        workspace=Path("/work"),
        alias_for=ALIASES.get,
    )


def _schedule_caller() -> ScheduleProcessCaller:
    process = ScheduleProcess(
        OwnedProcess(pid=123, birth=1.0, starttime=7),
        3,
        datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
    )
    return ScheduleProcessCaller(process, process.process, lambda: None)


async def test_shell_rows_allocate_renew_list_release_and_complete(tmp_path: Path) -> None:
    shells = _FakeShells()
    host = capability_host(tmp_path, lifecycle=LifecycleAccess(shells=shells))
    allocated = await sdk_routes.dispatch(
        host.service,
        _agent_caller(),
        AllocateShellSession(cwd="/work", ttl_seconds=60, label="dev"),
    )
    assert allocated == ShellSessionAllocated(
        session_id=0,
        pty_name="pty-dev",
        pty_socket=Path("/run/pty.sock"),
        expires_at=datetime(2026, 12, 17, 12, 30, tzinfo=UTC),
    )
    assert shells.allocated[0][0] == GRANDCHILD
    assert shells.allocated[0][2:] == (ALIASES[GRANDCHILD], Path("/work"))
    assert await sdk_routes.dispatch(
        host.service, _agent_caller(), RenewShellSession(session_id=0, ttl_seconds=120)
    ) == ShellSessionRenewed(
        previous_expires_at=datetime(2026, 12, 17, 12, 30, tzinfo=UTC),
        expires_at=datetime(2026, 12, 17, 12, 30, tzinfo=UTC),
    )
    assert await sdk_routes.dispatch(host.service, _agent_caller(), ListShellSessions()) == (
        ShellSessionsListed(sessions=(), pty_socket=Path("/run/pty.sock"))
    )
    assert (
        await sdk_routes.dispatch(host.service, _agent_caller(), ReleaseShellSession(session_id=0))
        == ShellSessionReleased()
    )
    assert await sdk_routes.dispatch(
        host.service, _agent_caller(), CompleteBackgroundShell(session_id=0, exit_code=0)
    ) == BackgroundShellCompleted(delivered=True)
    assert shells.released == [0]
    assert shells.completed == [(GRANDCHILD, 0, 0, None, False, False)]


async def test_shell_rows_report_missing_shells_as_unavailable(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    assert await sdk_routes.dispatch(
        host.service, _agent_caller(), AllocateShellSession(cwd="/work", ttl_seconds=60)
    ) == HostSDKRefusal(reason="unavailable")
    assert await sdk_routes.dispatch(host.service, _agent_caller(), ListShellSessions()) == (
        HostSDKRefusal(reason="unavailable")
    )
    assert await sdk_routes.dispatch(
        host.service, _agent_caller(), CompleteBackgroundShell(session_id=0, exit_code=0)
    ) == HostSDKRefusal(reason="unavailable")


async def test_lifecycle_rows_enforce_grants_and_report_missing_hooks(tmp_path: Path) -> None:
    restart_calls: list[UUID] = []

    async def restart(agent: UUID, request: RestartSelf, authorize: Callable[[], None]) -> None:
        del request
        authorize()
        restart_calls.append(agent)

    async def timeline(agent: UUID, request: ReadSelfTimeline) -> TimelinePageV4:
        assert agent == GRANDCHILD and request.before_seq is None
        return TimelinePageV4(
            head_seq="0",
            head_rev="0",
            items=(),
            run_status="idle",
            server_now="2026-12-21T00:00:00Z",
        )

    restart_request = RestartSelf(
        message="hand off", config_overlay=SelfRestartOverlay(harness=Harness.CODEX, llm_model="m")
    )
    lifecycle = LifecycleAccess(restart=restart, timeline=timeline)
    for grant, request in (
        ("self.restart", restart_request),
        ("self.timeline", ReadSelfTimeline()),
    ):
        host = capability_host(tmp_path / grant, lifecycle=lifecycle)
        assert await sdk_routes.dispatch(
            host.service, _agent_caller((grant,)), request
        ) == HostSDKRefusal(reason="unauthorized")
    host = capability_host(tmp_path / "ok", lifecycle=lifecycle)
    assert (
        await sdk_routes.dispatch(host.service, _agent_caller(), restart_request) == RestartQueued()
    )
    assert restart_calls == [GRANDCHILD]
    assert await sdk_routes.dispatch(
        host.service, _agent_caller(), ReadSelfTimeline()
    ) == SelfTimelineRead(
        page=TimelinePageV4(
            head_seq="0",
            head_rev="0",
            items=(),
            run_status="idle",
            server_now="2026-12-21T00:00:00Z",
        )
    )
    missing = capability_host(tmp_path / "missing")
    assert await sdk_routes.dispatch(
        missing.service, _agent_caller(), restart_request
    ) == HostSDKRefusal(reason="unauthorized")
    assert await sdk_routes.dispatch(
        missing.service, _agent_caller(), ReadSelfTimeline()
    ) == HostSDKRefusal(reason="unavailable")


async def test_shell_and_lifecycle_rows_refuse_schedule_processes(tmp_path: Path) -> None:
    async def no_restart(*_args: object) -> None:
        return None

    async def no_timeline(*_args: object) -> TimelinePageV4:
        return TimelinePageV4(
            head_seq="0",
            head_rev="0",
            items=(),
            run_status="idle",
            server_now="2026-12-21T00:00:00Z",
        )

    host = capability_host(
        tmp_path,
        lifecycle=LifecycleAccess(shells=_FakeShells(), restart=no_restart, timeline=no_timeline),
    )
    caller = _schedule_caller()
    requests = (
        AllocateShellSession(cwd="/work", ttl_seconds=60),
        RenewShellSession(session_id=0, ttl_seconds=60),
        ReleaseShellSession(session_id=0),
        ListShellSessions(),
        CompleteBackgroundShell(session_id=0, exit_code=0),
        RestartSelf(
            message="m", config_overlay=SelfRestartOverlay(harness=Harness.CODEX, llm_model="m")
        ),
        ReadSelfTimeline(),
    )
    for request in requests:
        assert await sdk_routes.dispatch(host.service, caller, request) == HostSDKRefusal(
            reason="unauthorized"
        ), type(request).__name__


async def test_detached_shell_completion_requires_agent_token_and_service_support(
    tmp_path: Path,
) -> None:
    shells = _FakeShells()
    host = capability_host(tmp_path / "shells", lifecycle=LifecycleAccess(shells=shells))
    proof = "completion-fixture"
    request = CompleteBackgroundShell(agent=ROOT, session_id=0, exit_code=0, completion_token=proof)
    result = await sdk_routes.dispatch(host.service, DetachedShellCaller(ROOT, proof), request)
    assert result == BackgroundShellCompleted(delivered=True)
    assert shells.completed == [(ROOT, 0, 0, proof, True, False)]
    assert await sdk_routes.dispatch(
        host.service,
        DetachedShellCaller(None, None),
        CompleteBackgroundShell(session_id=0, exit_code=0),
    ) == HostSDKRefusal(reason="unauthorized")
    missing = capability_host(tmp_path / "missing")
    assert await sdk_routes.dispatch(
        missing.service, DetachedShellCaller(ROOT, proof), request
    ) == HostSDKRefusal(reason="unavailable")
    assert await sdk_routes.dispatch(
        missing.service,
        DetachedShellCaller(None, None),
        CompleteBackgroundShell(session_id=0, exit_code=0),
    ) == HostSDKRefusal(reason="unavailable")


def test_shell_rows_carry_their_principal_and_grant_rules() -> None:
    by_key = {operation.key: operation for operation in OPERATIONS}
    for key, request in (
        ("shell_allocate", AllocateShellSession(cwd="/work", ttl_seconds=60)),
        ("shell_renew", RenewShellSession(session_id=0, ttl_seconds=60)),
        ("shell_release", ReleaseShellSession(session_id=0)),
        ("shell_list", ListShellSessions()),
    ):
        binding = by_key[key].sdk
        assert isinstance(binding, AgentSdkBinding)
        assert (
            binding.principal,
            binding.grant(request),
            binding.grant_before_service,
            binding.recheck_active,
        ) == ("agent", None, True, False)
    completion = by_key["shell_complete_background"].sdk
    assert isinstance(completion, ShellCompletionSdkBinding)
    assert (completion.principal, completion.request) == (
        "agent_or_detached_shell",
        CompleteBackgroundShell,
    )


def test_self_lifecycle_rows_carry_their_principal_and_grant_rules() -> None:
    by_key = {operation.key: operation for operation in OPERATIONS}
    restart = by_key["self_restart"].sdk
    assert isinstance(restart, AgentSdkBinding)
    request = RestartSelf(
        message="m", config_overlay=SelfRestartOverlay(harness=Harness.CODEX, llm_model="m")
    )
    assert (restart.principal, restart.grant(request), restart.recheck_active) == (
        "agent",
        "self.restart",
        False,
    )
    timeline = by_key["self_timeline"].sdk
    assert isinstance(timeline, AgentSdkBinding)
    assert (
        timeline.principal,
        timeline.grant(ReadSelfTimeline()),
        timeline.recheck_active,
        timeline.grant_before_service,
    ) == ("agent", "self.timeline", True, True)
