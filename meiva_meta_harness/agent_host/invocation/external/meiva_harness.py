"""Launch Meiva Harness sessions and project their read-only checkpoint records."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager, suppress
from pathlib import Path
from subprocess import SubprocessError
from typing import Protocol
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.quote import host_chat_quote, quoted_context
from base.api_contracts.harness.jsonl import (
    RECORD_BATCH_LIMIT,
    AncestorFrame,
    HostedContextFrame,
    InboundPeerFrame,
    InputFrame,
    InputMember,
    RecordRequest,
    input_uuid,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.api_contracts.harness.values import OpenQuestion
from base.clock import Clock
from base.host.private_storage import write_private_bytes
from meiva.support.context import HostedContext
from meiva_meta_harness.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from meiva_meta_harness.agent_host.invocation.external.meiva_harness_session import (
    MeivaHarnessSession,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    inbound_content,
    inbound_peer_for,
    inbound_received_at,
    inbound_source,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectionGap,
    RecordScan,
    TurnObservation,
    observe_meiva_turn,
    projection_gap,
)
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    attachment_notice,
    inbound_attachments,
)
from meiva_meta_harness.harness.delivery import HarnessInput
from meiva_meta_harness.harness.protocol import HarnessSession
from meiva_meta_harness.harness.session import SessionClosedError

from .meiva_harness_records import read_records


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

    def scan_record(
        self, agent: UUID, keys: Sequence[str], *, writer_alive: bool = False
    ) -> RecordScan:
        config = self._configs(agent)
        if config is None or not keys:
            return RecordScan()
        session_id = str(config.thread_id)
        observations: dict[str, TurnObservation] = {}
        gaps: list[ProjectionGap] = []
        now = self._clock.now()
        for start in range(0, len(keys), RECORD_BATCH_LIMIT):
            batch_keys = tuple(keys[start : start + RECORD_BATCH_LIMIT])
            try:
                batch = read_records(
                    config.executable,
                    config.environment,
                    RecordRequest(
                        version=2,
                        type="read_records",
                        agent=agent,
                        thread_id=config.thread_id,
                        meiva_home=config.meiva_home,
                        input_keys=batch_keys,
                        turn_refs=(),
                    ),
                )
            except (OSError, SubprocessError, ValueError) as error:
                gaps.append(projection_gap("meiva", session_id, "records", str(error), now))
                continue
            for committed in batch.turns:
                observation = observe_meiva_turn(committed)
                observations[observation.turn_key] = observation
            if not writer_alive:
                gaps.extend(
                    projection_gap(
                        "meiva",
                        session_id,
                        f"input:{key}",
                        "Consumed input has no final checkpoint seal",
                        now,
                    )
                    for key in batch.consumed_without_final
                )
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
            executable=config.executable,
            clock=self._clock,
            label=lambda: self._label_for(agent, config),
            questions=lambda: tuple(self._questions(agent)),
            hosted_context=hosted_context_frame(None if first is None else first.hosted_context),
            register=None if self._sdk is None else self._sdk.register_harness_process,
        )
        try:
            await session.start()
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
            version=2,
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
            opening_notes=request.opening_notes,
            hosted_context=hosted_context_frame(request.hosted_context),
        )


def hosted_context_frame(context: HostedContext | None) -> HostedContextFrame | None:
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
