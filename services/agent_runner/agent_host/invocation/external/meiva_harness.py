"""Launch Meiva Harness sessions and project their read-only checkpoint records."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager, suppress
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Protocol
from uuid import UUID

from langchain_core.messages import BaseMessage, HumanMessage

from base.agents.context import HostedContext
from base.agents.messages.quote import host_chat_quote, quoted_context
from base.agents.questions.model import OpenQuestion
from base.agents.upload_delivery.host_attachments import attachment_notice, inbound_attachments
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.db.sqlite.schemas.meiva_harness import MEIVA_HARNESS_DB
from base.host.private_storage import write_private_bytes
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import SessionClosedError
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.agent_runner.agent_host.invocation.external.meiva_harness_session import (
    MeivaHarnessSession,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    inbound_content,
    inbound_peer_for,
    inbound_received_at,
    inbound_source,
)
from services.agent_runner.agent_host.invocation.projected_turn import (
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    projection_gap,
)
from services.meiva_harness.launch_spec import HarnessLaunchSpec, dump_launch_spec
from services.meiva_harness.protocol import (
    AncestorFrame,
    HostedContextFrame,
    InboundPeerFrame,
    InputFrame,
    InputMember,
    OpeningNote,
    input_uuid,
)
from services.meiva_harness.record import (
    HARNESS_DB_FILENAME,
    CheckpointReference,
    consumed_input_keys,
    read_harness_result,
    read_harness_turn_messages,
    recover_final_checkpoint_for_key,
)

_SQLITE_TIMEOUT_S = 5.0


class HarnessProcessSDK(Protocol):
    path: Path

    def register_harness_process(
        self, agent: UUID, workspace: Path, pid: int, *, disabled: tuple[str, ...]
    ) -> AbstractContextManager[None]: ...


class MeivaHarnessSessions:
    def __init__(
        self,
        configs: Callable[[UUID], MeivaHarnessConfig | None],
        writes: HostLocalWrites,
        *,
        clock: Clock,
        questions: Callable[[UUID], Sequence[OpenQuestion]] | None = None,
        label_for: Callable[[UUID, MeivaHarnessConfig], str | None] | None = None,
        sdk: HarnessProcessSDK | None = None,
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
        self._before_offer = before_offer

    def configured(self, agent: UUID) -> bool:
        return self._configs(agent) is not None

    def active_harness(self, agent: UUID) -> Harness | None:
        return Harness.MEIVA if self.configured(agent) else None

    def config(self, agent: UUID) -> MeivaHarnessConfig | None:
        return self._configs(agent)

    def read_reply(self, agent: UUID, result: ProjectedTurnResult, inbox_id: int) -> str:
        if result.harness != "meiva" or result.checkpoint_id is None:
            raise ValueError("Meiva harness reply requires its committed checkpoint reference")
        database = self._database(agent)
        if not database.is_file():
            raise ValueError("Meiva harness database is missing")
        reference = CheckpointReference(checkpoint_id=result.checkpoint_id, inbox_id=inbox_id)
        try:
            with MEIVA_HARNESS_DB.read(database, timeout_s=_SQLITE_TIMEOUT_S) as conn:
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
            with MEIVA_HARNESS_DB.read(database, timeout_s=_SQLITE_TIMEOUT_S) as conn:
                return read_harness_turn_messages(
                    conn,
                    session_id=result.session_id,
                    provider_turn_id=result.provider_turn_id,
                    evidence_ref=reference.model_dump_json(),
                )
        except (OSError, SQLiteError, ValueError):
            return []

    def scan_record(
        self, agent: UUID, keys: Sequence[str], *, writer_alive: bool = False
    ) -> RecordScan:
        config = self._configs(agent)
        database = self._database(agent)
        if config is None or not keys or not database.is_file():
            return RecordScan()
        session_id = str(config.thread_id)
        observations: dict[str, TurnObservation] = {}
        gaps: list[ProjectionGap] = []
        now = self._clock.now()
        try:
            with MEIVA_HARNESS_DB.read(database, timeout_s=_SQLITE_TIMEOUT_S) as conn:
                for key in consumed_input_keys(conn, keys):
                    observation = _record_observation(conn, session_id, key)
                    if observation is not None:
                        observations[observation.turn_key] = observation
                    elif not writer_alive:
                        gaps.append(
                            projection_gap(
                                "meiva",
                                session_id,
                                f"{database}#{key}",
                                "Consumed input has no final checkpoint seal",
                                now,
                            )
                        )
        except (OSError, SQLiteError, ValueError) as error:
            gaps.append(projection_gap("meiva", session_id, str(database), str(error), now))
        # A queued suffix may be inspected before an earlier key. Order by the record's
        # monotonic checkpoint identity before allocating any timeline sequence.
        turns = sorted(observations.values(), key=lambda item: item.result.checkpoint_id or "")
        return RecordScan(tuple(turns), tuple(gaps))

    async def open_session(self, agent: UUID, first: HarnessTurn | None = None) -> HarnessSession:
        config = self._configs(agent)
        if config is None:
            raise SessionClosedError("The configured Meiva Harness is unavailable")
        with self._writes.local_turn_transaction(agent, write=False) as (_conn, authority):
            if not authority.writable:
                raise SessionClosedError("Agent is not active on this host")
        spec_path, spec = self._materialize(config)
        session = MeivaHarnessSession(
            spec,
            spec_path,
            clock=self._clock,
            label=lambda: self._label_for(agent, config),
            questions=lambda: tuple(self._questions(agent)),
            hosted_context=_hosted_context_frame(None if first is None else first.hosted_context),
            context_window=config.context_window,
            register=None if self._sdk is None else self._sdk.register_harness_process,
        )
        try:
            await session.start(resume=str(config.thread_id) if spec.database.is_file() else None)
        finally:
            _cleanup_file(spec_path)
        return session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, turn: HarnessTurn
    ) -> HarnessInput:
        if not isinstance(session, MeivaHarnessSession) or agent != turn.agent:
            raise ValueError("Meiva Harness input is bound to a different agent session")
        if self._before_offer is not None:
            await self._before_offer(turn)
        frame = self._input_frame(turn, session)
        session.prepare(frame)
        # The ARP payload carries the original envelopes. The non-empty source is used as the
        # common delivery value for attachment-only members.
        return HarnessInput.of(turn.key, frame.text or frame.attachment_notice or frame.source)

    def _materialize(self, config: MeivaHarnessConfig) -> tuple[Path, HarnessLaunchSpec]:
        spec_path = config.host_home / "run" / "meiva_harness" / f"{config.agent}.json"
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

    def _input_frame(self, request: HarnessTurn, session: MeivaHarnessSession) -> InputFrame:
        first = request.members[0]
        with self._writes.local_turn_transaction(request.agent, write=False) as (conn, _):
            members: list[InputMember] = []
            for fact in request.members:
                source = inbound_source(fact)
                peer = inbound_peer_for(source, request.sender_lookup, fact)
                members.append(
                    InputMember(
                        text=quoted_context(
                            inbound_content(fact), host_chat_quote(fact.payload_json)
                        ),
                        source=source,
                        created_at=inbound_received_at(conn, fact.receipt.inbox_id),
                        peer=None
                        if peer is None
                        else InboundPeerFrame(
                            alias=peer.alias, label=peer.label, schedule_id=peer.schedule_id
                        ),
                        attachment_notice=attachment_notice(inbound_attachments(fact.payload_json)),
                    )
                )
        lead, *followers = members
        return InputFrame(
            input_key=request.key,
            input_uuid=input_uuid(request.key),
            inbox_id=first.receipt.inbox_id,
            text=lead.text,
            source=lead.source,
            created_at=lead.created_at,
            claimed_at=self._clock.now(),
            peer=lead.peer,
            attachment_notice=lead.attachment_notice,
            followers=tuple(followers),
            label=session.label(),
            open_questions=session.questions(),
            opening_notes=tuple(_opening_note(note) for note in request.opening_notes),
            hosted_context=_hosted_context_frame(request.hosted_context),
        )


def _record_observation(conn: Connection, session_id: str, key: str) -> TurnObservation | None:
    found = recover_final_checkpoint_for_key(conn, session_id=session_id, input_key=key)
    if found is None:
        return None
    reference, turn, consumed, interrupted = found
    return TurnObservation(
        ProjectedTurnResult(
            harness="meiva",
            session_id=session_id,
            provider_turn_id=str(turn),
            checkpoint_id=reference.checkpoint_id,
        ),
        ProjectedTurnStatus.INTERRUPTED if interrupted else ProjectedTurnStatus.COMPLETED,
        consumed,
        "input",
        failure_reason=ProjectedTurnFailure.INTERRUPTED if interrupted else None,
    )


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
    "MeivaHarnessSessions",
    "clean_stale_run_files",
]
