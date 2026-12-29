"""Pure row-building projections for `LiveUserAgent` and `LiveDescendant` roster entries."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from uuid import UUID

from base.api_contracts.conversation.chat.live_chat import (
    LiveAgentParent,
    LiveContextUsage,
    LiveDescendant,
    LiveHostModel,
    LiveOperations,
    LiveShell,
    LiveUserAgent,
)
from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.capabilities.host_capability_wire.sessions.results import (
    ShellSessionRow,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.agent.agent_liveness import derive_state
from base.lm.harness import ContextUsage
from mmhr.agent_host.invocation.host_runtime.user_views.agent_record import (
    EMPTY_SCHEDULE_RUNTIME,
    AgentRecord,
    ScheduleRuntimeState,
    project_active_schedules,
)
from mmhr.agent_host.invocation.host_runtime.user_views.chat_view import (
    on_user_roster,
)
from mmhr.agent_host.invocation.hosted.rows import Runner

from .harness_projection import platform_shell
from .models import RosterRead, WorkerIdentity


def foreground_state(
    agent: UUID,
    attached: AttachedRunStatus | None,
    *,
    bridge_binding: bool | None,
    running_turn_id: Callable[[UUID], str | None],
) -> tuple[bool, bool]:
    if attached is not None:
        effective = "unavailable" if bridge_binding is False else attached
        return effective != "unavailable", effective == "running"
    return True, running_turn_id(agent) is not None


def effective_capabilities(
    agent: UUID,
    runner: Runner,
    capabilities: LiveOperations,
    *,
    has_workspace: Callable[[UUID], bool] | None,
) -> LiveOperations:
    if runner is Runner.CLOUD:
        return capabilities.model_copy(
            update={"stop": False, "attachments": None, "workspace_files": None}
        )
    if runner is Runner.HOST:
        return capabilities
    workspace_files = (
        True
        if capabilities.workspace_files and (has_workspace is None or has_workspace(agent))
        else None
    )
    return capabilities.model_copy(
        update={"stop": False, "attachments": True, "workspace_files": workspace_files}
    )


def context_reading(
    agent: UUID, context_usage: Callable[[UUID], ContextUsage | None] | None
) -> LiveContextUsage | None:
    if context_usage is None:
        return None
    reading = context_usage(agent)
    if reading is None:
        return None
    return LiveContextUsage(used_tokens=reading.used_tokens, window_tokens=reading.window_tokens)


def project_shells(
    agent: UUID,
    count: int,
    *,
    include_shells: bool,
    shell_rows: Callable[[UUID], tuple[ShellSessionRow, ...]] | None,
) -> tuple[tuple[LiveShell, ...], int]:
    if include_shells and count and shell_rows is not None:
        platform_shells = tuple(platform_shell(item) for item in shell_rows(agent))
        return platform_shells, len(platform_shells)
    return (), count


def build_worker_descendant(
    agent: UUID,
    identity: WorkerIdentity,
    record: AgentRecord,
    *,
    alias: int | None,
    shells: int,
    reachable: bool,
    working: bool,
    harness: Harness,
    node: str,
    schedule_runtime: ScheduleRuntimeState = EMPTY_SCHEDULE_RUNTIME,
) -> LiveDescendant:
    platform = (
        None if alias is None else project_active_schedules(record.schedules, schedule_runtime)
    )
    schedules = len(platform or ())
    is_active = working or shells > 0 or schedules > 0
    return LiveDescendant(
        agent=agent,
        alias=None if alias is None else str(alias),
        label=record.label_or(identity.label),
        status="running" if working else "idling",
        harness=harness,
        node=node,
        model=identity.model,
        last_active_at=record.last_activity,
        display_to_user=on_user_roster(
            born_displayed=identity.born_displayed, choice=record.choice
        ),
        active_schedules=platform or None,
        active_shells_count=shells,
        active_schedules_count=schedules,
        working=working,
        active=is_active,
        liveness=derive_state(reachable=reachable, working=working, active=is_active),
    )


def _parent_for(
    agent: UUID,
    workers: Mapping[UUID, WorkerIdentity],
    alias_for: Callable[[UUID], int | None],
) -> LiveAgentParent | None:
    identity = workers.get(agent)
    if identity is None or identity.parent is None:
        return None
    alias = alias_for(identity.parent)
    return LiveAgentParent(agent=identity.parent, alias=None if alias is None else str(alias))


def build_live_user_agent(
    agent: UUID,
    read: RosterRead,
    harness: Harness,
    capabilities: LiveOperations,
    *,
    include_schedules: bool,
    include_shells: bool,
    node: str,
    workers: Mapping[UUID, WorkerIdentity],
    alias_for: Callable[[UUID], int | None],
    models: Mapping[UUID, LiveHostModel],
    shell_rows: Callable[[UUID], tuple[ShellSessionRow, ...]] | None,
    birth_labels: Callable[[UUID], str | None] | None,
    birth_displays: Callable[[UUID], bool] | None,
    birth_fork_sources: Callable[[UUID], UUID | None] | None,
    context_usage: Callable[[UUID], ContextUsage | None] | None,
    running_turn_id: Callable[[UUID], str | None],
    has_workspace: Callable[[UUID], bool] | None,
    last_contact: Callable[[UUID], datetime | None] | None,
    schedule_runtime: ScheduleRuntimeState = EMPTY_SCHEDULE_RUNTIME,
) -> LiveUserAgent:
    hosted, record = read.hosted[agent], read.records[agent]
    alias = alias_for(agent)
    effective_caps = effective_capabilities(
        agent, hosted.runner, capabilities, has_workspace=has_workspace
    )
    reachable, working = foreground_state(
        agent,
        record.attached,
        bridge_binding=read.bridge_bindings.get(agent),
        running_turn_id=running_turn_id,
    )
    platform_shells, shell_count = project_shells(
        agent, read.shells.get(agent, 0), include_shells=include_shells, shell_rows=shell_rows
    )
    schedules = (
        project_active_schedules(record.schedules, schedule_runtime)
        if include_schedules and alias is not None
        else None
    )
    birth = None if birth_labels is None else birth_labels(agent)
    born_displayed = birth_displays is None or birth_displays(agent)
    identity = workers.get(agent)
    return LiveUserAgent(
        agent=agent,
        harness=harness,
        node=node,
        capabilities=effective_caps,
        status="running" if working else "idling",
        working=working,
        liveness=None if reachable else "unavailable",
        last_seen_at=(None if reachable or last_contact is None else last_contact(agent)),
        chat_view=record.chat_view(born_displayed=born_displayed),
        alias=None if alias is None else str(alias),
        label=record.label_or(birth),
        parent=_parent_for(agent, workers, alias_for),
        host_model=models.get(agent),
        context_usage=context_reading(agent, context_usage),
        active_schedules=schedules,
        shells=platform_shells or None,
        active_shells_count=shell_count,
        moving_to=hosted.moving_to,
        nested_under=None if identity is None else identity.nested_under,
        fork_source_agent=(None if birth_fork_sources is None else birth_fork_sources(agent)),
    )
