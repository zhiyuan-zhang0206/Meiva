"""The Meiva Harness process driver: spawn, ARP frame writer and read-only readers.

The driver presents the same ``run_turn`` and steering contract as the external CLI harnesses.
The harness process owns ``meiva_harness.db``; this module only writes its launch spec and reads
its record read-only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from langchain_core.messages import BaseMessage, HumanMessage
from pydantic import ValidationError

from base.agents.context import HostedContext
from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import NotCurrentHostError
from base.agents.messages.envelope import wrap_inbound
from base.agents.messages.quote import host_chat_quote, quoted_context
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.questions.model import OpenQuestion
from base.agents.upload_delivery.host_attachments import attachment_notice, inbound_attachments
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.db.sqlite.write import read_transaction
from base.host.private_storage import write_private_bytes
from base.lm.attach.context_budget import latest_input_tokens
from base.lm.harness import ContextUsage
from base.lm.harness.session import BackgroundItem
from base.log import logger
from services.agent_runner.agent_host.invocation.external.host_writer_fence import WriterFence
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessOutcomeStatus,
    HarnessSteering,
    HarnessTurn,
    HarnessTurnOutcome,
    HostLocalWrites,
    inbound_content,
    inbound_peer_for,
    inbound_received_at,
    inbound_source,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnContractError,
    HostTurnNotSubmittedError,
    HostTurnOutcomeUnknownError,
    HostTurnResult,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from services.agent_runner.agent_host.invocation.provider.context_window import ContextUsageStore
from services.agent_runner.agent_host.invocation.provider.reply_stream import VisibleDraft
from services.meiva_harness.launch_spec import HarnessLaunchSpec, dump_launch_spec
from services.meiva_harness.protocol import (
    AcceptedFrame,
    AncestorFrame,
    ErrorFrame,
    HarnessFrame,
    HostedContextFrame,
    InboundPeerFrame,
    InputFrame,
    InterruptFrame,
    OpeningNote,
    ResultFrame,
    input_uuid,
    parse_harness_frame,
)
from services.meiva_harness.record import (
    HARNESS_DB_FILENAME,
    CheckpointReference,
    consumed_input_keys,
    consumed_inputs_for_checkpoint,
    find_final_checkpoint_for_key,
    read_harness_result,
    read_harness_turn_messages,
)

_SQLITE_TIMEOUT_S = 5.0
_PROCESS_EXIT_TIMEOUT_S = 5.0
_FRAME_ERROR_DETAIL_CHARS = 2000


class HarnessProcessSDK(Protocol):
    path: Path

    def register_harness_process(
        self, agent: UUID, workspace: Path, pid: int, *, disabled: tuple[str, ...]
    ) -> AbstractContextManager[None]: ...


@dataclass(slots=True)
class _Running:
    agent: UUID
    process: asyncio.subprocess.Process
    loop: asyncio.AbstractEventLoop
    stdin_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    accepted: bool = False
    steered: dict[str, HarnessTurn] = field(default_factory=dict)
    steering: HarnessSteering | None = None
    closed: bool = False
    controls: asyncio.TaskGroup | None = None

    @property
    def alive(self) -> bool:
        return self.process.returncode is None and not self.closed


class MeivaHarnessDriver:
    def __init__(
        self,
        configs: Callable[[UUID], MeivaHarnessConfig | None],
        writes: HostLocalWrites,
        *,
        clock: Clock,
        questions: Callable[[UUID], Sequence[OpenQuestion]] | None = None,
        label_for: Callable[[UUID, MeivaHarnessConfig], str | None] | None = None,
        sdk: HarnessProcessSDK | None = None,
        fence: WriterFence | None = None,
        context_meter: ContextUsageStore | None = None,
        before_offer: Callable[[HarnessTurn], Awaitable[None]] | None = None,
    ) -> None:
        self._configs = configs
        self._writes = writes
        self._clock = clock
        self._questions: Callable[[UUID], Sequence[OpenQuestion]] = (
            (lambda _agent: ()) if questions is None else questions
        )
        self._label_for: Callable[[UUID, MeivaHarnessConfig], str | None] = (
            (lambda _agent, config: config.birth_label) if label_for is None else label_for
        )
        self._sdk = sdk
        self._fence = WriterFence(writes) if fence is None else fence
        self._context_meter = context_meter
        self._before_offer = before_offer
        self._running: dict[UUID, _Running] = {}

    def configured(self, agent: UUID) -> bool:
        return self._configs(agent) is not None

    def active_harness(self, agent: UUID) -> Harness | None:
        return Harness.MEIVA if self.configured(agent) else None

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        del agent
        return ()

    async def quiesce(self, agent: UUID) -> None:
        del agent

    def config(self, agent: UUID) -> MeivaHarnessConfig | None:
        return self._configs(agent)

    def interrupt(self, agent: UUID) -> bool:
        running = self._running.get(agent)
        if running is None or not running.alive or running.process.stdin is None:
            return False

        def schedule() -> None:
            self._schedule_interrupt(running)

        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if current is running.loop:
            schedule()
        else:
            try:
                _ = running.loop.call_soon_threadsafe(schedule)
            except RuntimeError:
                return False
        return True

    def _schedule_interrupt(self, running: _Running) -> None:
        controls = running.controls
        if not running.alive or controls is None:
            return
        try:
            _ = controls.create_task(self._write_interrupt(running))
        except RuntimeError:
            return

    async def _write_interrupt(self, running: _Running) -> None:
        try:
            await self._write_frame(running, InterruptFrame())
        except (OSError, RuntimeError, ValueError):
            logger.opt(exception=True).warning("Meiva harness interrupt frame could not be written")

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        del agent
        return ()

    def consumed_inputs(self, agent: UUID, keys: tuple[str, ...]) -> frozenset[str] | None:
        database = self._database(agent)
        if not database.is_file():
            return None
        try:
            with read_transaction(database, timeout_s=_SQLITE_TIMEOUT_S) as conn:
                return consumed_input_keys(conn, keys)
        except (OSError, SQLiteError, ValueError):
            return None

    def read_reply(self, agent: UUID, result: ProjectedTurnResult, inbox_id: int) -> str:
        if result.harness != "meiva" or result.checkpoint_id is None:
            raise ValueError("Meiva harness reply requires its committed checkpoint reference")
        database = self._database(agent)
        if not database.is_file():
            raise ValueError("Meiva harness database is missing")
        reference = CheckpointReference(checkpoint_id=result.checkpoint_id, inbox_id=inbox_id)
        try:
            with read_transaction(database, timeout_s=_SQLITE_TIMEOUT_S) as conn:
                _, reply = read_harness_result(
                    conn,
                    session_id=result.session_id,
                    provider_turn_id=result.provider_turn_id,
                    evidence_ref=reference.model_dump_json(),
                )
        except (OSError, SQLiteError, ValueError) as error:
            raise ValueError("Meiva harness reply record is unavailable") from error
        if reply is None:
            raise ValueError("Meiva Harness checkpoint has no published reply")
        return reply

    def read_reply_text(
        self, agent: UUID, result: ProjectedTurnResult, inbox_id: int
    ) -> str | None:
        try:
            return self.read_reply(agent, result, inbox_id)
        except (OSError, SQLiteError, ValueError):
            return None

    def read_turn_messages(
        self, agent: UUID, result: ProjectedTurnResult, inbox_id: int
    ) -> list[BaseMessage]:
        if result.harness != "meiva" or result.checkpoint_id is None:
            return []
        database = self._database(agent)
        if not database.is_file():
            return []
        reference = CheckpointReference(checkpoint_id=result.checkpoint_id, inbox_id=inbox_id)
        try:
            with read_transaction(database, timeout_s=_SQLITE_TIMEOUT_S) as conn:
                return read_harness_turn_messages(
                    conn,
                    session_id=result.session_id,
                    provider_turn_id=result.provider_turn_id,
                    evidence_ref=reference.model_dump_json(),
                )
        except (OSError, SQLiteError, ValueError):
            return []

    def prove_completion(
        self, agent: UUID, _previous: HostTurnResult | None, input_key: str
    ) -> HostTurnResult | None:
        config = self._configs(agent)
        if config is None:
            return None
        database = self._database(agent)
        if not database.is_file():
            return None
        try:
            with read_transaction(database, timeout_s=_SQLITE_TIMEOUT_S) as conn:
                found = find_final_checkpoint_for_key(
                    conn, session_id=str(config.thread_id), input_key=input_key
                )
                if found is None:
                    return None
                reference, turn = found
                checked, _ = read_harness_result(
                    conn,
                    session_id=str(config.thread_id),
                    provider_turn_id=str(turn),
                    evidence_ref=reference.model_dump_json(),
                )
                consumed = consumed_inputs_for_checkpoint(conn, checked)
                if not consumed:
                    return None
                keys = tuple(key for key, _inbox in consumed)
                ref = CheckpointReference(
                    checkpoint_id=reference.checkpoint_id,
                    inbox_id=consumed[-1][1],
                ).model_dump_json()
                _, reply = read_harness_result(
                    conn,
                    session_id=str(config.thread_id),
                    provider_turn_id=str(turn),
                    evidence_ref=ref,
                )
        except (OSError, SQLiteError, ValueError):
            return None
        return HostTurnResult(
            harness="meiva",
            session_id=str(config.thread_id),
            provider_turn_id=str(turn),
            evidence_ref=ref,
            reply_ref=ref if reply is not None else None,
            input_keys=keys,
        )

    async def run_turn(
        self,
        request: HarnessTurn,
        *,
        draft: VisibleDraft | None = None,
        on_work_step: Callable[[TimelineItem, int | None], None] | None = None,
    ) -> HarnessTurnOutcome:
        del draft, on_work_step
        agent = request.agent
        config = self._configs(agent)
        if config is None:
            raise HostTurnNotSubmittedError("The configured Meiva fallback is unavailable")
        with self._writes.local_turn_transaction(agent, write=False) as (_conn, authority):
            if not authority.writable:
                raise HostTurnNotSubmittedError("Agent is not active on this host")
        if not self._fence.isolate(agent):
            raise HostTurnNotSubmittedError("The provider writer survived isolation")
        root = self._input_frame(config, request, opening_notes=request.opening_notes)
        spec_path, spec = self._materialize(config, root.input_key)
        try:
            return await self._run_harness_process(agent, config, request, root, spec_path, spec)
        finally:
            _cleanup_file(spec_path)

    async def _run_harness_process(
        self,
        agent: UUID,
        config: MeivaHarnessConfig,
        request: HarnessTurn,
        root: InputFrame,
        spec_path: Path,
        spec: HarnessLaunchSpec,
    ) -> HarnessTurnOutcome:
        try:
            async with asyncio.TaskGroup() as controls:
                return await self._run_registered(
                    agent, config, request, root, spec_path, spec, controls
                )
        except BaseExceptionGroup as group:
            if len(group.exceptions) == 1:
                raise group.exceptions[0] from None
            raise

    async def _run_registered(
        self,
        agent: UUID,
        config: MeivaHarnessConfig,
        request: HarnessTurn,
        root: InputFrame,
        spec_path: Path,
        spec: HarnessLaunchSpec,
        controls: asyncio.TaskGroup,
    ) -> HarnessTurnOutcome:
        process: asyncio.subprocess.Process | None = None
        running: _Running | None = None
        try:
            process = await self._spawn(config, spec_path, spec.environment)
            running = _Running(
                agent,
                process,
                asyncio.get_running_loop(),
                steering=request.steering,
                controls=controls,
            )
            self._running[agent] = running
            self._fence.record(agent, process.pid)
            with ExitStack() as registrations:
                if self._sdk is not None:
                    _ = registrations.enter_context(
                        self._sdk.register_harness_process(
                            agent,
                            config.workspace,
                            process.pid,
                            disabled=config.sdk_disable,
                        )
                    )
                await self._write_frame(running, root)
                result = await self._driven(running, config, request, root)
                if self._context_meter is not None:
                    reading = await asyncio.to_thread(
                        self._context_reading,
                        agent,
                        config,
                        result,
                        request.inbound.receipt.inbox_id,
                    )
                    if reading is not None:
                        self._context_meter.record(agent, reading)
                return result
        finally:
            if running is not None:
                _ = self._running.pop(agent, None)
                await self._finish_process(running)
            if process is not None:
                try:
                    self._fence.forget(agent, process.pid)
                except (NotCurrentHostError, OSError, SQLiteError, ValueError):
                    logger.warning("Could not clear the Meiva harness process record")

    async def _driven(
        self,
        running: _Running,
        config: MeivaHarnessConfig,
        request: HarnessTurn,
        root: InputFrame,
    ) -> HarnessTurnOutcome:
        try:
            async with asyncio.TaskGroup() as tasks:
                steering_task = (
                    None
                    if request.steering is None
                    else tasks.create_task(self._steer(running, config, request.steering))
                )
                try:
                    return await self._await_result(running, config, root)
                finally:
                    if steering_task is not None:
                        _ = steering_task.cancel()
        except BaseExceptionGroup as group:
            if len(group.exceptions) == 1:
                raise group.exceptions[0] from None
            raise

    def _context_reading(
        self,
        agent: UUID,
        config: MeivaHarnessConfig,
        result: HarnessTurnOutcome,
        inbox_id: int,
    ) -> ContextUsage | None:
        for observation in reversed(result.observations):
            if not isinstance(observation, TurnObservation):
                continue
            projected = observation.result
            if projected.checkpoint_id is None:
                continue
            used = latest_input_tokens(self.read_turn_messages(agent, projected, inbox_id))
            if used is not None:
                return ContextUsage(used_tokens=used, window_tokens=config.context_window)
        return None

    async def _spawn(
        self, config: MeivaHarnessConfig, spec_path: Path, environment: Mapping[str, str]
    ) -> asyncio.subprocess.Process:
        argv = (
            str(config.executable),
            "-I",
            "-B",
            "-X",
            "utf8",
            "-m",
            "services.meiva_harness",
            "--spec",
            str(spec_path),
        )
        try:
            return await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                cwd=str(config.workspace),
                env=dict(environment),
            )
        except OSError as error:
            raise HostTurnNotSubmittedError(
                f"Meiva harness could not start: {type(error).__name__}"
            ) from error

    def _materialize(
        self, config: MeivaHarnessConfig, input_key: str
    ) -> tuple[Path, HarnessLaunchSpec]:
        run_dir = config.meiva_home / "run" / "meiva_harness"
        token = f"{config.agent}-{input_key}"
        spec_path = run_dir / f"{token}.json"
        socket = None if self._sdk is None else self._sdk.path
        spec = config.launch_spec(host_sdk_socket=socket)
        try:
            write_private_bytes(spec_path, dump_launch_spec(spec))
        except BaseException:
            _cleanup_file(spec_path)
            raise
        return spec_path, spec

    def _database(self, agent: UUID) -> Path:
        return self._writes.node.agent_state_dir / str(agent) / HARNESS_DB_FILENAME

    def _input_frame(
        self,
        config: MeivaHarnessConfig,
        request: HarnessTurn,
        *,
        opening_notes: Sequence[BaseMessage],
    ) -> InputFrame:
        first = request.members[0]
        receipt = first.receipt
        with self._writes.local_turn_transaction(receipt.agent, write=False) as (conn, _):
            created_at = inbound_received_at(conn, receipt.inbox_id)
        source = inbound_source(first)
        peer = inbound_peer_for(source, request.sender_lookup, first)
        timestamps = config.settings.get("message_timestamps")
        if not isinstance(timestamps, bool):
            raise TypeError("Meiva harness message_timestamps setting must be a boolean")
        policy = TimestampPolicy.from_clock(self._clock, timestamps_enabled=timestamps)
        parts: list[str] = []
        for index, fact in enumerate(request.members):
            member_source = inbound_source(fact)
            rendered = quoted_context(inbound_content(fact), host_chat_quote(fact.payload_json))
            if index > 0:
                with self._writes.local_turn_transaction(receipt.agent, write=False) as (
                    conn,
                    _,
                ):
                    member_created = inbound_received_at(conn, fact.receipt.inbox_id)
                member_peer = inbound_peer_for(member_source, request.sender_lookup, fact)
                notice = attachment_notice(inbound_attachments(fact.payload_json))
                body = rendered if notice is None else f"{rendered}\n\n{notice}"
                rendered = wrap_inbound(
                    body,
                    member_source,
                    inputs=policy,
                    created_at=member_created,
                    peer=member_peer,
                )
            parts.append(rendered)
        text = "\n\n".join(part for part in parts if part)
        notice = attachment_notice(inbound_attachments(first.payload_json))
        label = self._label_for(receipt.agent, config)
        questions = self._questions(receipt.agent)
        return InputFrame(
            input_key=request.key,
            input_uuid=input_uuid(request.key),
            inbox_id=receipt.inbox_id,
            text=text,
            source=source,
            created_at=created_at,
            claimed_at=self._clock.now(),
            peer=(
                None
                if peer is None
                else InboundPeerFrame(
                    alias=peer.alias, label=peer.label, schedule_id=peer.schedule_id
                )
            ),
            attachment_notice=notice,
            label=label,
            open_questions=tuple(questions),
            opening_notes=tuple(_opening_note(note) for note in opening_notes),
            hosted_context=_hosted_context_frame(request.hosted_context),
        )

    async def _write_frame(self, running: _Running, frame: InputFrame | InterruptFrame) -> None:
        stdin = running.process.stdin
        if stdin is None or running.process.returncode is not None:
            raise OSError("Meiva harness stdin is closed")
        async with running.stdin_lock:
            stdin.write(frame.model_dump_json().encode("utf-8") + b"\n")
            await stdin.drain()

    async def _steer(
        self, running: _Running, config: MeivaHarnessConfig, steering: HarnessSteering
    ) -> None:
        try:
            while running.alive:
                _ = await steering.wake.wait()
                steering.wake.clear()
                while True:
                    entry = steering.reserve()
                    if entry is None:
                        break
                    key = entry.key
                    if self._before_offer is not None:
                        await self._before_offer(entry)
                    frame = self._input_frame(config, entry, opening_notes=())
                    if not await self._offer(running, frame, steering, key):
                        break
                    running.steered[key] = entry
        except asyncio.CancelledError:
            return
        except (OSError, RuntimeError, ValueError):
            logger.opt(exception=True).warning("Meiva harness steering stopped")

    async def _offer(
        self,
        running: _Running,
        frame: InputFrame,
        steering: HarnessSteering,
        key: str,
    ) -> bool:
        try:
            await self._write_frame(running, frame)
            return True
        except (OSError, RuntimeError):
            steering.reject(key)
            return False

    async def _await_result(
        self,
        running: _Running,
        config: MeivaHarnessConfig,
        root: InputFrame,
    ) -> HarnessTurnOutcome:
        result, failure = await _read_harness_frames(running)
        if failure is not None:
            if failure.phase == "before_accept":
                raise HostTurnNotSubmittedError(failure.detail)
            raise HostTurnContractError(failure.detail)
        if result is None:
            await self._wait_exit(running.process)
            code = running.process.returncode
            if not running.accepted:
                raise HostTurnNotSubmittedError(
                    f"Meiva harness exited before accepting the turn (exit {code})"
                )
            raise HostTurnOutcomeUnknownError(
                f"Meiva harness exited without a result (exit {code})"
            )
        if result.inbox_id != root.inbox_id:
            raise HostTurnContractError("Meiva harness result names a different inbox input")
        keys = result.input_keys
        if root.input_key not in keys:
            raise HostTurnContractError("Meiva harness did not consume its foreground input")
        known = {root.input_key, *running.steered}
        unknown = set(keys) - known
        if unknown:
            raise HostTurnContractError("Meiva harness consumed an unknown steering input")
        steering = running.steering
        if steering is not None:
            for key in tuple(running.steered):
                if key in keys:
                    steering.acknowledge(key)
                else:
                    steering.reject(key)
        status = (
            ProjectedTurnStatus.INTERRUPTED
            if result.status == "interrupted"
            else ProjectedTurnStatus.COMPLETED
        )
        outcome_status = (
            HarnessOutcomeStatus.INTERRUPTED
            if result.status == "interrupted"
            else HarnessOutcomeStatus.COMPLETED
        )
        observation = TurnObservation(
            ProjectedTurnResult(
                harness="meiva",
                session_id=str(config.thread_id),
                provider_turn_id=str(result.turn),
                checkpoint_id=result.checkpoint_id,
            ),
            status,
            tuple(keys),
            "input",
            failure_reason=(
                ProjectedTurnFailure.INTERRUPTED
                if status is ProjectedTurnStatus.INTERRUPTED
                else None
            ),
        )
        return HarnessTurnOutcome(
            outcome_status,
            "meiva",
            session_id=str(config.thread_id),
            provider_turn_id=str(result.turn),
            checkpoint_id=result.checkpoint_id,
            input_keys=tuple(keys),
            detail=result.detail,
            observations=(observation,),
        )

    async def _wait_exit(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            _ = await asyncio.wait_for(process.wait(), timeout=_PROCESS_EXIT_TIMEOUT_S)
        except TimeoutError:
            process.terminate()
            try:
                _ = await asyncio.wait_for(process.wait(), timeout=2.0)
            except TimeoutError:
                process.kill()
                _ = await process.wait()

    async def _finish_process(self, running: _Running) -> None:
        process = running.process
        if running.closed:
            return
        running.closed = True
        if process.stdin is not None:
            with suppress(OSError, RuntimeError):
                process.stdin.close()
        if process.returncode is None:
            await self._wait_exit(process)


async def _read_harness_frames(
    running: _Running,
) -> tuple[ResultFrame | None, ErrorFrame | None]:
    if running.process.stdout is None:
        raise HostTurnContractError("Meiva harness stdout pipe is unavailable")
    result: ResultFrame | None = None
    failure: ErrorFrame | None = None
    while True:
        line = await running.process.stdout.readline()
        if not line:
            return result, failure
        frame = _parse_harness_line(line)
        match frame:
            case AcceptedFrame():
                running.accepted = True
            case ErrorFrame():
                return None, frame
            case ResultFrame():
                return frame, None


def _parse_harness_line(line: bytes) -> HarnessFrame:
    try:
        return parse_harness_frame(line)
    except ValidationError as exc:
        detail = str(exc)
        if len(detail) > _FRAME_ERROR_DETAIL_CHARS:
            detail = detail[:_FRAME_ERROR_DETAIL_CHARS] + "..."
        raise HostTurnContractError(f"Meiva harness emitted an invalid frame: {detail}") from exc


def _opening_note(message: BaseMessage) -> OpeningNote:
    if not isinstance(message, HumanMessage):
        raise TypeError("input opening notes must be human messages")
    return OpeningNote.model_validate(
        {
            "content": message.content,
            "additional_kwargs": dict(message.additional_kwargs),
            "response_metadata": dict(message.response_metadata),
            "name": message.name,
            "id": message.id,
        }
    )


def _hosted_context_frame(context: HostedContext | None) -> HostedContextFrame | None:
    if context is None:
        return None
    rows = context.ancestors()
    local_host = context.local_host
    if not isinstance(local_host, str) or not local_host:
        raise ValueError("hosted context has no local host name")
    ancestors: list[AncestorFrame] = []
    for row, path in rows:
        host = row.host
        if host is not None and not isinstance(host, str):
            raise ValueError("born ancestor host name is not a string")
        ancestors.append(
            AncestorFrame(
                agent_id=row.agent_id,
                label=row.label,
                host=host,
                depth=row.depth,
                workspace=path,
            )
        )
    return HostedContextFrame(
        workspace=context.workspace,
        shared_memory=context.shared_memory,
        local_host=local_host,
        ancestors=tuple(ancestors),
    )


def clean_stale_run_files(home: Path) -> tuple[Path, ...]:
    """Remove spec files a host crash or restart left under ``run/meiva_harness``."""
    run_dir = home / "run" / "meiva_harness"
    if not run_dir.is_dir() or run_dir.is_symlink():
        return ()
    removed: list[Path] = []
    for path in sorted(run_dir.iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            path.unlink()
        except OSError:
            continue
        removed.append(path)
    return tuple(removed)


def _cleanup_file(path: Path) -> None:
    with suppress(OSError):
        path.unlink(missing_ok=True)


__all__ = [
    "HarnessProcessSDK",
    "MeivaHarnessDriver",
    "clean_stale_run_files",
]
