from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol, TypeGuard
from uuid import UUID

from base.daemon.schedules.occurrence import (
    ClaimStoreResult,
    OccurrenceKey,
    OccurrenceRecord,
    OccurrenceStorePort,
    TransitionStoreResult,
)
from base.daemon.schedules.owner_read_store import ScheduleOutcome
from base.native_process.process_control import ProcessControl
from services.wake.schedule_manager.occurrence_consumer import settle_occurrence
from services.wake.schedule_manager.run_custody import (
    SYSTEM_PROCESS_IDENTITY_CONTROL,
    GroupLiveness,
    ProcessIdentityControl,
    RunClaim,
    capture_run_leader,
    clear_run_claim,
    kill_run_group,
    read_run_state_json,
    write_run_claim,
)

__all__ = [
    "FixedScheduleLaunchRequest",
    "GatedChildHandle",
    "GatedChildSettlement",
    "GatedOccurrenceDispatchResult",
    "OccurrenceHostPort",
    "dispatch_gated_occurrence",
]


def _is_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class FixedScheduleLaunchRequest[Owner: UUID | str]:
    owner: Owner
    occurrence_key: OccurrenceKey
    schedule_id: int
    run_id: int
    work_dir: Path
    command_prefix: tuple[str, ...]
    env: Mapping[str, str]
    deadline: datetime
    outcome_path: Path
    expected_generation: int | None = None
    admitted_at: datetime | None = None

    def __post_init__(self) -> None:
        if isinstance(self.schedule_id, bool) or self.schedule_id < 1:
            raise ValueError("schedule_id must be a positive integer")
        if isinstance(self.run_id, bool) or self.run_id < 1:
            raise ValueError("run_id must be a positive integer")
        if not self.command_prefix:
            raise ValueError("command_prefix must be non-empty")
        if self.deadline.tzinfo is None or self.deadline.utcoffset() is None:
            raise ValueError("deadline must be timezone-aware")
        generation = self.expected_generation
        if generation is not None and (type(generation) is not int or generation < 0):
            raise ValueError("expected owner generation must be a nonnegative integer")


@dataclass(frozen=True)
class GatedChildHandle:
    claim_record: OccurrenceRecord
    run_claim: RunClaim
    child: subprocess.Popen[bytes]
    work_dir: Path
    outcome_path: Path


@dataclass(frozen=True)
class GatedChildSettlement:
    returncode: int | None
    timed_out: bool
    known_completed: bool
    transition: TransitionStoreResult | None
    group_liveness: GroupLiveness | None = None


@dataclass(frozen=True)
class GatedOccurrenceDispatchResult:
    launched: bool
    claim: ClaimStoreResult
    handle: GatedChildHandle | None
    settlement: GatedChildSettlement | None


class OccurrenceHostPort[Owner: UUID | str](Protocol):
    def occurrence_store(
        self, owner: Owner, /, *, settle_while_frozen: bool = False
    ) -> OccurrenceStorePort: ...

    def start_occurrence[Run](
        self,
        owner: Owner,
        /,
        key: OccurrenceKey,
        *,
        start: Callable[[OccurrenceRecord], Run],
        admitted_at: datetime | None = None,
    ) -> tuple[ClaimStoreResult, Run | None]: ...


def _stop_gated_child(child: subprocess.Popen[bytes]) -> bool:
    try:
        child.kill()
        _ = child.wait(timeout=2)
    except ProcessLookupError:
        return child.poll() is not None
    except subprocess.TimeoutExpired:
        return False
    return True


def _release_launch_gate(write_fd: int) -> None:
    if os.write(write_fd, b"\x01") != 1:
        raise RuntimeError("single-round launch gate accepted no byte")


def _cleanup_failed_launch(
    child: subprocess.Popen[bytes] | None,
    work_dir: Path,
    run_id: int,
) -> None:
    if child is None or _stop_gated_child(child):
        clear_run_claim(work_dir, run_id)


def _close_fd(fd: int) -> None:
    if fd >= 0:
        os.close(fd)


def _start_and_register_gated_child[Owner: UUID | str](
    request: FixedScheduleLaunchRequest[Owner],
    claim_record: OccurrenceRecord,
    *,
    process_control: ProcessControl,
    before_gate_release: Callable[[GatedChildHandle], None] | None = None,
) -> GatedChildHandle:
    if (
        request.expected_generation is not None
        and request.expected_generation != claim_record.owner_generation
    ):
        raise ValueError("schedule launch request belongs to another owner generation")
    request.work_dir.mkdir(parents=True, exist_ok=True)
    custody_dir = request.outcome_path.parent
    custody_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    request.outcome_path.unlink(missing_ok=True)
    read_fd, write_fd = os.pipe()
    child: subprocess.Popen[bytes] | None = None
    try:
        with (custody_dir / "latest.log").open("wb") as output:
            child = subprocess.Popen(  # noqa: S603
                (*request.command_prefix, str(read_fd)),
                cwd=request.work_dir,
                env=dict(request.env),
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(read_fd,),
            )
        os.close(read_fd)
        read_fd = -1
        leader = capture_run_leader(child.pid, process_control=process_control)
        run_claim = RunClaim(
            request.schedule_id,
            request.run_id,
            leader,
            leader.pid,
            request.deadline,
        )
        _ = write_run_claim(custody_dir, run_claim)
        handle = GatedChildHandle(
            claim_record=claim_record,
            run_claim=run_claim,
            child=child,
            work_dir=request.work_dir,
            outcome_path=request.outcome_path,
        )
        if before_gate_release is not None:
            before_gate_release(handle)
        _release_launch_gate(write_fd)
    except Exception:
        _cleanup_failed_launch(child, custody_dir, request.run_id)
        raise
    finally:
        _close_fd(read_fd)
        _close_fd(write_fd)
    return handle


def read_outcome_ok(path: Path, *, expected_run_id: int) -> bool:
    return _read_outcome_exit_code(path, expected_run_id=expected_run_id) == 0


def _read_outcome_exit_code(path: Path, *, expected_run_id: int) -> int | None:
    try:
        raw = read_run_state_json(path)
    except (OSError, ValueError, RecursionError):
        return None
    if not _is_dict(raw):
        return None
    ok = raw.get("ok")
    returncode = raw.get("returncode")
    timed_out = raw.get("timed_out")
    run_id = raw.get("run_id")
    if (
        not isinstance(ok, bool)
        or not _is_int(returncode)
        or not 0 <= returncode <= 255
        or timed_out is not False
        or not _is_int(run_id)
        or run_id != expected_run_id
        or ok != (returncode == 0)
    ):
        return None
    return returncode


def _kill_group_on_timeout(
    handle: GatedChildHandle,
    *,
    process_control: ProcessControl,
    identity_control: ProcessIdentityControl,
) -> GroupLiveness:
    observation = kill_run_group(
        handle.run_claim,
        process_control=process_control,
        identity_control=identity_control,
    )
    with suppress(subprocess.TimeoutExpired):
        _ = handle.child.wait(timeout=0.5)
    if observation.group is GroupLiveness.EMPTY:
        clear_run_claim(handle.outcome_path.parent, handle.run_claim.run_id)
    return observation.group


def _await_gated_child_and_settle(
    store: OccurrenceStorePort,
    handle: GatedChildHandle,
    *,
    timeout_s: float,
    process_control: ProcessControl,
    identity_control: ProcessIdentityControl,
    effects_resolved: Callable[[], bool] | None,
    before_settlement: Callable[[ScheduleOutcome], None] | None,
) -> GatedChildSettlement:
    timed_out = False
    returncode: int | None = None
    group_liveness: GroupLiveness | None = None
    try:
        returncode = handle.child.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        group_liveness = _kill_group_on_timeout(
            handle,
            process_control=process_control,
            identity_control=identity_control,
        )

    known_completed = (
        not timed_out
        and returncode is not None
        and returncode
        == _read_outcome_exit_code(handle.outcome_path, expected_run_id=handle.run_claim.run_id)
        and (effects_resolved is None or effects_resolved())
    )
    if before_settlement is not None:
        if known_completed:
            outcome = ScheduleOutcome.SUCCEEDED if returncode == 0 else ScheduleOutcome.FAILED
        else:
            outcome = ScheduleOutcome.TIMEOUT if timed_out else ScheduleOutcome.UNKNOWN
        before_settlement(outcome)
    trans_res = settle_occurrence(
        store,
        handle.claim_record.key,
        expected_generation=handle.claim_record.owner_generation,
        known_completed=known_completed,
    )
    return GatedChildSettlement(
        returncode=returncode,
        timed_out=timed_out,
        known_completed=known_completed,
        transition=trans_res,
        group_liveness=group_liveness,
    )


def dispatch_gated_occurrence[Owner: UUID | str](
    host: OccurrenceHostPort[Owner],
    request: FixedScheduleLaunchRequest[Owner],
    *,
    process_control: ProcessControl,
    wait_timeout_s: float,
    identity_control: ProcessIdentityControl = SYSTEM_PROCESS_IDENTITY_CONTROL,
    before_gate_release: Callable[[GatedChildHandle], None] | None = None,
    effects_resolved: Callable[[], bool] | None = None,
    before_settlement: Callable[[ScheduleOutcome], None] | None = None,
) -> GatedOccurrenceDispatchResult:
    claim_res, handle = host.start_occurrence(
        request.owner,
        request.occurrence_key,
        admitted_at=request.admitted_at,
        start=lambda record: _start_and_register_gated_child(
            request,
            record,
            process_control=process_control,
            before_gate_release=before_gate_release,
        ),
    )
    if not claim_res.inserted or handle is None:
        return GatedOccurrenceDispatchResult(
            launched=False,
            claim=claim_res,
            handle=None,
            settlement=None,
        )
    settlement = _await_gated_child_and_settle(
        host.occurrence_store(request.owner, settle_while_frozen=True),
        handle,
        timeout_s=wait_timeout_s,
        process_control=process_control,
        identity_control=identity_control,
        effects_resolved=effects_resolved,
        before_settlement=before_settlement,
    )
    return GatedOccurrenceDispatchResult(
        launched=True,
        claim=claim_res,
        handle=handle,
        settlement=settlement,
    )
