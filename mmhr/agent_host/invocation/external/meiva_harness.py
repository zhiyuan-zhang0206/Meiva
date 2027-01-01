"""Launch Meiva Harness sessions and project their read-only checkpoint records."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager, suppress
from pathlib import Path
from subprocess import SubprocessError
from typing import Protocol
from uuid import UUID

from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.inbox.quote import host_chat_quote, quoted_context
from base.api_contracts.harness.arp.commands import HarnessInput, TextBlock
from base.api_contracts.harness.arp.events import ArpEvent
from base.api_contracts.harness.arp.jsonl import (
    RECORD_BATCH_LIMIT,
    CommittedTurn,
    InboundPeerFrame,
    InputMember,
    MeivaPrompt,
    RecordBatch,
    RecordRequest,
    TurnRef,
)
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.api_contracts.harness.values import OpenQuestion
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock import Clock
from base.host.private_storage import write_private_bytes
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.session import SessionClosedError
from base.lm.harness.session.failure import HarnessConfigurationError, HarnessStartError
from mmhr.agent_host.invocation.composer.input_context import (
    InputContext,
    SessionContext,
)
from mmhr.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from mmhr.agent_host.invocation.external.meiva_harness_session import (
    MeivaHarnessSession,
)
from mmhr.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    inbound_content,
    inbound_peer_for,
    inbound_received_at,
    inbound_source,
)
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectionGap,
    RecordScan,
    TurnObservation,
    observe_meiva_turn,
    projection_gap,
)
from mmhr.agent_host.invocation.provider.context_window import (
    ContextWindow,
    RefreshPoint,
)
from mmhr.domain.upload_delivery.host_attachments import (
    attachment_notice,
    inbound_attachments,
)

from .meiva_harness_records import checkpoint_database, read_call_page, read_records


class HarnessProcessSDK(Protocol):
    path: Path

    def register_harness_process(self, agent: UUID, pid: int) -> AbstractContextManager[None]: ...


class MeivaHarnessSessions:
    def __init__(
        self,
        configs: Callable[[UUID], MeivaHarnessConfig | None],
        writes: HostLocalWrites,
        *,
        clock: Clock,
        input_context: InputContext,
        questions: Callable[[UUID], Sequence[OpenQuestion]] | None = None,
        sdk: HarnessProcessSDK | None = None,
        before_offer: Callable[[HarnessTurn], Awaitable[None]] | None = None,
    ) -> None:
        self._configs = configs
        self._writes = writes
        self._clock = clock
        self._questions: Callable[[UUID], Sequence[OpenQuestion]] = (
            (lambda _agent: ()) if questions is None else questions
        )
        self._input_context = input_context
        self._given: dict[HarnessSession, SessionContext] = {}
        self._sdk = sdk
        self._before_offer = before_offer

    def configured(self, agent: UUID) -> bool:
        return self._configs(agent) is not None

    def active_harness(self, agent: UUID) -> Harness | None:
        return Harness.MEIVA if self.configured(agent) else None

    def config(self, agent: UUID) -> MeivaHarnessConfig | None:
        return self._configs(agent)

    def read_turn(self, agent: UUID, turn: ProjectedTurnResult) -> CommittedTurn | None:
        """What the record holds of a turn that was projected before; None when it is not there."""
        config = self._configs(agent)
        if config is None or turn.checkpoint_id is None:
            return None
        ref = TurnRef(
            session_id=turn.session_id,
            turn_id=turn.provider_turn_id,
            checkpoint_id=turn.checkpoint_id,
        )
        batch = read_records(
            config.executable,
            config.environment,
            RecordRequest(
                version=3,
                type="read_records",
                agent=agent,
                thread_id=config.thread_id,
                meiva_home=config.meiva_home,
                input_keys=(),
                turn_refs=(ref,),
            ),
        )
        return next(iter(batch.turns), None)

    def scan_record(
        self, agent: UUID, keys: Sequence[str], *, writer_alive: bool = False
    ) -> RecordScan:
        config = self._configs(agent)
        if config is None or not keys:
            return RecordScan()
        session_id = config.thread_id
        observations: dict[str, TurnObservation] = {}
        gaps: list[ProjectionGap] = []
        unfinished: list[str] = []
        absent: set[str] = set()
        database = checkpoint_database(config.meiva_home, agent)
        now = self._clock.now()
        for start in range(0, len(keys), RECORD_BATCH_LIMIT):
            batch_keys = tuple(keys[start : start + RECORD_BATCH_LIMIT])
            try:
                batch = read_records(
                    config.executable,
                    config.environment,
                    RecordRequest(
                        version=3,
                        type="read_records",
                        agent=agent,
                        thread_id=config.thread_id,
                        meiva_home=config.meiva_home,
                        input_keys=batch_keys,
                        turn_refs=(),
                    ),
                )
            except (OSError, SubprocessError, ValueError) as error:
                gaps.append(
                    projection_gap("meiva", session_id, "records", str(error), now, input_keys=None)
                )
                continue
            gaps.extend(
                projection_gap(
                    "meiva",
                    session_id,
                    f"checkpoint:{turn.checkpoint_id}"
                    if turn.checkpoint_id is not None
                    else f"input:{turn.input_keys[0]}",
                    turn.detail,
                    now,
                    input_keys=turn.input_keys,
                )
                for turn in batch.unreadable
            )
            for committed in batch.turns:
                observation = observe_meiva_turn(committed)
                observations[observation.turn_key] = observation
            if not writer_alive:
                unfinished.extend(batch.consumed_without_final)
                # The wire uses the same missing keys for a missing DB and a negative lookup.
                if database.is_file():
                    absent.update(batch.missing_input_keys)
        turns = sorted(observations.values(), key=lambda item: item.result.checkpoint_id or "")
        return RecordScan(
            tuple(turns),
            tuple(gaps),
            unfinished=tuple(unfinished),
            verified_absent=frozenset(absent),
        )

    def read_call_page(self, agent: UUID, after_seq: int) -> RecordBatch | None:
        """Read usage evidence independently of the agent's inputs and committed turns."""
        config = self._configs(agent)
        if config is None:
            return None
        return read_call_page(
            config.executable,
            config.environment,
            agent=agent,
            thread_id=config.thread_id,
            meiva_home=config.meiva_home,
            after_seq=after_seq,
        )

    async def open_session(self, agent: UUID) -> HarnessSession:
        config = self._configs(agent)
        if config is None:
            raise SessionClosedError("The configured Meiva Harness is unavailable")
        spec_path, spec = await asyncio.to_thread(self._materialize, agent, config)
        session = MeivaHarnessSession(
            spec,
            spec_path,
            executable=config.executable,
            clock=self._clock,
            questions=lambda: tuple(self._questions(agent)),
            register=None if self._sdk is None else self._sdk.register_harness_process,
        )
        try:
            await session.start()
        except HarnessConfigurationError:
            raise
        except Exception as error:
            raise HarnessStartError(session.harness, session.exit_code) from error
        finally:
            _cleanup_file(spec_path)
        self._given[session] = SessionContext(
            ContextWindow(resumed=session.has_standing_context, refresh_at=RefreshPoint.COMPACTION)
        )
        return session

    async def prepare_input(
        self, agent: UUID, session: HarnessSession, turn: HarnessTurn
    ) -> HarnessInput:
        config = self._configs(agent)
        if not isinstance(session, MeivaHarnessSession) or agent != turn.agent or config is None:
            raise ValueError("Meiva Harness input is bound to a different agent session")
        if self._before_offer is not None:
            await self._before_offer(turn)
        prompt = await asyncio.to_thread(self._prompt, turn, session)
        lead = await self._input_context.lead(self._given[session], turn, config, _no_record)
        return HarnessInput(turn.key, (TextBlock(lead),) if lead else (), prompt=prompt)

    def session_identity(self, session: HarnessSession) -> str:
        if not isinstance(session, MeivaHarnessSession):
            raise TypeError("Not a session of the Meiva Harness")
        return session.session_id

    def withdraw_input(self, session: HarnessSession, key: str) -> None:
        self._input_context.withdraw(self._given[session], key)

    async def observe_event(self, agent: UUID, session: HarnessSession, event: ArpEvent) -> None:
        if not isinstance(session, MeivaHarnessSession):
            raise TypeError("Not a session of the Meiva Harness")
        await self._input_context.observe(
            agent, self._given[session], event, session.refresh_standing
        )

    def forget_session(self, session: HarnessSession) -> None:
        """Release what the session was given after its events have drained."""
        del self._given[session]

    def _materialize(
        self, agent: UUID, config: MeivaHarnessConfig
    ) -> tuple[Path, HarnessLaunchSpec]:
        _ = self._writes.require_active(agent)
        spec_path = config.host_home / "run" / "meiva_harness" / f"{config.agent}.json"
        socket = None if self._sdk is None else self._sdk.path
        spec = config.launch_spec(host_sdk_socket=socket)
        try:
            write_private_bytes(spec_path, dump_launch_spec(spec))
        except BaseException:
            _cleanup_file(spec_path)
            raise
        return spec_path, spec

    def _prompt(self, request: HarnessTurn, session: MeivaHarnessSession) -> MeivaPrompt:
        first = request.members[0]
        with self._writes.local_turn_transaction(request.agent, write=False) as (conn, _):
            members: list[InputMember] = []
            for fact in request.members:
                # The handoff is lead text, including when another member opens the turn.
                if fact.kind is InboxKind.HARNESS_HANDOFF and fact is not first:
                    continue
                source = inbound_source(fact)
                peer = inbound_peer_for(source, request.sender_lookup, fact)
                members.append(
                    InputMember(
                        # The handoff itself is in the lead text.
                        text=""
                        if fact.kind is InboxKind.HARNESS_HANDOFF
                        else quoted_context(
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
        return MeivaPrompt(
            inbox_id=first.receipt.inbox_id,
            text=lead.text,
            source=lead.source,
            created_at=lead.created_at,
            claimed_at=self._clock.now(),
            peer=lead.peer,
            attachment_notice=lead.attachment_notice,
            followers=tuple(followers),
            open_questions=session.questions(),
        )


async def _no_record() -> None:
    """Meiva Harness reports every compaction itself, so no record needs checking for one."""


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
