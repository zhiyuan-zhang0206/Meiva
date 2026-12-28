"""The listing and actions of `HostSchedulesService` over a real engine."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Generator
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest

from meiva_meta_harness.agent_host.invocation.host_schedules.contracts import (
    HostSchedulePeerRequest,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    read_tail_lines,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.service import HostSchedulesService
from meiva_meta_harness.agent_host.invocation.host_schedules.store import NewSchedule
from meiva_meta_harness.domain.inbox.host_write import (
    MessageNotDeliveredError,
    MessageRefusedError,
    PrincipalNotAuthorizedError,
)

from .engine_rig import OWNER, T0, Rig, make_rig

_TARGET = UUID("0190a000-0000-7000-8000-00000000f002")
_CREATOR = UUID("0190a000-0000-7000-8000-00000000f003")
_EVERY = ScheduleTrigger(kind="every", timezone="UTC", interval_seconds=300)


@pytest.fixture
def rig(tmp_path: Path) -> Generator[Rig]:
    made = make_rig(tmp_path)
    yield made
    made.engine.stop()


def _message(message: str = "wake up") -> NewSchedule:
    return NewSchedule(
        name="ping",
        description=None,
        trigger=_EVERY,
        action="message",
        timeout_seconds=60,
        next_fire_at=T0 + timedelta(hours=1),
        created_by=f"agent:{_CREATOR}",
        target_agent_uuid=str(_TARGET),
        message=message,
    )


def _script(text: str) -> NewSchedule:
    return NewSchedule(
        name="poll",
        description=None,
        trigger=_EVERY,
        action="script",
        timeout_seconds=60,
        next_fire_at=T0 + timedelta(hours=1),
        created_by=f"agent:{_CREATOR}",
        script_text=text,
    )


def _service(
    rig: Rig, alias: Callable[[UUID], int | None] = lambda _agent: None
) -> HostSchedulesService:
    state = rig.databases.root / "state" / str(OWNER)
    state.mkdir(parents=True)
    # The Host keeps each Agent's database in a directory of its own.
    (state / "agent.db").symlink_to(rig.databases.root / f"{OWNER}.db")
    return HostSchedulesService(
        node="mini",
        known_hosts=frozenset({"mini"}),
        clock=rig.clock,
        engine=rig.engine,
        agent_state_dir=state.parent,
        agents=lambda: (OWNER,),
        agent_alias=alias,
    )


def _statuses(service: HostSchedulesService) -> list[str]:
    status, raw, _ = asyncio.run(service.execute_local(HostSchedulePeerRequest(action="list")))
    assert status == 200
    return [entry.status for entry in HostSchedulesSnapshot.model_validate_json(raw).schedules]


def test_the_list_shows_a_run_started_by_hand(rig: Rig) -> None:
    service = _service(rig)
    row = rig.engine.create(OWNER, _script("import time; time.sleep(60)"))
    assert _statuses(service) == ["scheduled"]
    _ = rig.engine.run_now(OWNER, row.id)
    assert _statuses(service) == ["running"]


def test_the_list_shows_when_an_agent_is_no_longer_paused(rig: Rig) -> None:
    service = _service(rig)
    _ = rig.engine.create(OWNER, _message())
    rig.databases.frozen.add(OWNER)
    _ = rig.engine.tick()
    rig.databases.frozen.clear()
    assert _statuses(service) == ["paused"]
    rig.clock.at = T0 + timedelta(minutes=6)
    _ = rig.engine.tick()
    assert _statuses(service) == ["scheduled"]


def test_a_change_while_the_list_is_read_is_in_the_next_one(rig: Rig) -> None:
    row = rig.engine.create(OWNER, _message())
    stop = [row.id]

    # The rows are read already when the alias of their creator is looked up.
    def alias(agent: UUID) -> int | None:
        if agent == _CREATOR and stop:
            _ = rig.engine.set_enabled(OWNER, stop.pop(), enabled=False)
        return None

    service = _service(rig, alias)
    assert _statuses(service) == ["scheduled"]
    assert _statuses(service) == ["stopped"]


@pytest.mark.parametrize(
    "refusal",
    [
        MessageNotDeliveredError("machine air cannot be reached"),
        MessageRefusedError("the target takes no schedule messages"),
        PrincipalNotAuthorizedError("the target does not take messages from here"),
    ],
)
def test_a_run_by_hand_that_is_not_delivered_says_why(rig: Rig, refusal: Exception) -> None:
    service = _service(rig)
    row = rig.engine.create(None, _message())
    rig.sink.failing[_TARGET] = refusal
    target = HostScheduleTarget(host="mini", scope="machine", id=row.id)
    status, raw, _ = asyncio.run(
        service.execute_local(HostSchedulePeerRequest(action="run_now", target=target))
    )
    assert status == 409
    assert str(refusal) in raw.decode()


def test_a_long_log_without_line_ends_is_shown(tmp_path: Path) -> None:
    log = tmp_path / "latest.log"
    _ = log.write_bytes(b"\r50%" * 200_000)
    assert read_tail_lines(log, lines=2) == ["50%", "50%"]
    _ = log.write_bytes(b"cut off " * 100_000 + b"\nlast line\n")
    assert read_tail_lines(log, lines=9) == ["last line"]
