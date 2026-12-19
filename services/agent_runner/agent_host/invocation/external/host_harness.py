from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from functools import partial
from sqlite3 import Error as SQLiteError
from uuid import UUID

from langchain_core.messages import HumanMessage

from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import NotCurrentHostError
from base.agents.messages.kwargs import NoteTag
from base.agents.messages.quote import host_chat_quote, quoted_context
from base.agents.messages.timestamp_policy import TimestampPolicy, TimestampSource
from base.agents.to_user.steps.host_store import read_agent_steps
from base.agents.to_user.steps.model import EMPTY_STEPS, AgentSteps
from base.agents.to_user.steps.render import STEPS_COMPACT_REMINDER, steps_context_text
from base.agents.upload_delivery.host_attachments import (
    AttachmentInfo,
    attachment_notice,
    inbound_attachments,
    read_claimed_attachment,
)
from base.api_contracts.agent_contract import Harness
from base.clock import Clock
from base.host.boundary.untyped import object_sequence
from base.lm.attach.files import image_dimensions_from_bytes
from base.lm.harness import ContextUsage, HarnessInput, HarnessQuotaExhaustedError, ImageBlock
from base.lm.harness.antigravity.transcript.input_store import MAX_SCAN_BYTES
from base.lm.harness.delivery import (
    IMAGE_MIME_TYPES,
    MAX_IMAGE_BYTES,
    MAX_INPUT_IMAGE_BYTES,
    InputBlock,
    TextBlock,
)
from base.lm.harness.session import BackgroundItem
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from base.log import logger
from meiva.input_composer.compose import inbox_text, note, text_input
from services.agent_runner.agent_host.invocation.host_local import (
    CHAT_INBOUND_KINDS,
    HARNESS_HANDOFF_KIND,
    HarnessOutcomeStatus,
    HarnessTurn,
    HarnessTurnOutcome,
    HostLocalWrites,
    QuotaWarningNote,
    inbound_content,
    inbound_peer_for,
    inbound_received_at,
    inbound_source,
    is_compact_composer_command,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnNotSubmittedError,
    HostTurnRecord,
    ProjectionGap,
    TurnObservation,
)
from services.agent_runner.agent_host.invocation.provider.codex_resident import (
    OpenCodexSession,
)
from services.agent_runner.agent_host.invocation.provider.context_window import (
    ContextUsageStore,
    WindowRequest,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    HostHarnessOutcome,
    ProviderChatSteering,
    open_host_codex_session,
)
from services.agent_runner.agent_host.invocation.provider.reply_stream import (
    ProviderReplyDrafts,
    VisibleDraft,
)
from services.agent_runner.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps

from .host_agy_residents import HostAgyResidents
from .host_agy_writer import HostAgyWriter
from .host_commands import SkillLoader
from .host_commands import expand_external_slash_input as _expand_slash
from .host_compact import compact_turn, is_compact_result
from .host_projection import ExternalRecordSource, scan_external_record
from .host_residents import CliTurnObserver, HostResidents
from .host_turn_interruption import (
    AgyTurnInterruption,
    agy_isolation_digest,
    dry_run_unknown_agy_turn,
    interrupt_unknown_agy_turn,
    prepare_agy_interruption,
)
from .host_writer_fence import WriterFence
from .input_context import (
    compose_external_context,
    external_handoff_context,
    render_external_window,
)
from .resident_policy import ResidentPolicy

# meiva:link base/lm/harness/docs/host-turn.md


def _outcome_terminal(
    result: HostHarnessOutcome,
) -> tuple[HarnessOutcomeStatus, str | None, HarnessQuotaExhaustedError | None]:
    if result.status == "quota_exhausted" and result.quota is not None:
        return HarnessOutcomeStatus.QUOTA_EXHAUSTED, result.detail, result.quota
    if result.status == "auth_failed":
        logger.warning("Provider authentication failed; the turn failed as not submitted")
    if result.status in ("not_submitted", "auth_failed", "resume_mismatch"):
        return HarnessOutcomeStatus.NOT_SUBMITTED, result.detail or "Provider startup failed", None
    if result.status == "interrupted":
        return (
            HarnessOutcomeStatus.INTERRUPTED,
            result.detail or "The provider ended the turn on request",
            None,
        )
    if result.status == "unsealed_stop":
        detail = "Antigravity stopped without a verifiable native projection"
        return HarnessOutcomeStatus.INTERRUPTED, detail, None
    if result.status != "completed":
        return HarnessOutcomeStatus.UNKNOWN, result.detail or "Provider outcome is unknown", None
    if result.session_id is None:
        return (
            HarnessOutcomeStatus.FAILED,
            "Provider completed a turn without a session identity",
            None,
        )
    return HarnessOutcomeStatus.COMPLETED, None, None


class HostHarnessAdapter:
    def __init__(
        self,
        configs: Mapping[UUID, HostHarnessConfig],
        writes: HostLocalWrites,
        *,
        clock: Clock,
        register_tools: Callable[[HarnessTurn, HostHarnessConfig], HostToolLaunch] | None = None,
        load_skills: SkillLoader | None = None,
        fence: WriterFence | None = None,
        resident_policy: ResidentPolicy | None = None,
        observe_cli_turn: CliTurnObserver | None = None,
        timestamps: TimestampSource | None = None,
        context_usage: ContextUsageStore | None = None,
        open_codex: OpenCodexSession = open_host_codex_session,
    ) -> None:
        self._configs = dict(configs)
        self._writes = writes
        self._clock = clock
        self._timestamps = timestamps
        self._register_tools = register_tools
        self._writer = HostAgyWriter(writes, clock.now)
        self._load_skills = load_skills
        self._prompted_skills: dict[UUID, tuple[str, frozenset[str]]] = {}
        self._fence = WriterFence(writes) if fence is None else fence
        self._context_usage = context_usage or ContextUsageStore()
        self._cli = HostResidents(
            writes,
            clock,
            policy=resident_policy,
            record_writer=self._fence.record,
            context_usage=self._context_usage,
            isolate_writer=self._fence.isolate,
            open_codex=open_codex,
        )
        self._cli.on_cli_turn = observe_cli_turn
        self._agy = HostAgyResidents(
            writes,
            clock,
            self._writer,
            self._fence.record,
            policy=resident_policy,
            context_usage=self._context_usage,
        )
        self._agy.on_cli_turn = observe_cli_turn

    @asynccontextmanager
    async def resident_scope(self) -> AsyncGenerator[None]:
        async with self._cli.closing(), asyncio.TaskGroup() as tasks:
            self._cli.bind(tasks)
            self._agy.bind(tasks)
            try:
                yield
            finally:
                await self.close()
                self._cli.bind(None)
                self._agy.bind(None)

    def register_birth(self, agent: UUID, config: HostHarnessConfig) -> None:
        if agent in self._configs:
            raise ValueError("A live birth requires a newly configured Agent and provider session")
        self._configs[agent] = config

    async def _prepare_resume(
        self, request: HarnessTurn, config: HostHarnessConfig
    ) -> tuple[str | None, str | None, tuple[str, ...]]:
        previous, handoff = request.previous, config.external_handoff
        if previous is None:
            if handoff is not None:
                raise HostTurnNotSubmittedError("The external handoff has no completed source turn")
            return None, None, ()
        result = previous.result
        provider_home = config.record_provider_home(result.harness)
        if provider_home is None:
            raise HostTurnNotSubmittedError(
                "The confirmed provider session belongs to a different harness"
            )
        if result.harness == config.harness.value:
            if is_compact_result(result):
                return result.session_id, None, ()
            reply = previous.reply
            return result.session_id, None, () if reply is None else (reply,)
        receipt = request.inbound.receipt
        if (
            handoff is None
            or not handoff.matches_result(result)
            or receipt.inbox_id <= handoff.inbox_id
        ):
            raise HostTurnNotSubmittedError("The input is outside the external handoff boundary")
        return None, None if request.opening_notes else external_handoff_context(handoff), ()

    async def run_turn(
        self,
        request: HarnessTurn,
        *,
        draft: VisibleDraft | None = None,
        on_work_step: Callable[[TimelineItem, int | None], None] | None = None,
    ) -> HarnessTurnOutcome:
        agent = request.agent
        config = self._configs[agent]
        with self._writes.local_turn_transaction(agent, write=False) as (_conn, authority):
            if not authority.writable:
                return HarnessTurnOutcome(
                    HarnessOutcomeStatus.NOT_SUBMITTED,
                    config.harness.value,
                    detail="Agent is not active on this host",
                )
        compact = any(
            fact.kind == "chat" and is_compact_composer_command(inbound_content(fact))
            for fact in request.members
        )
        if compact:
            if len(request.members) != 1:
                raise HostTurnNotSubmittedError("A compact command must be delivered alone")
            return await compact_turn(self._cli, self._agy, request, config, draft=draft)
        resume, handoff_context, history = await self._prepare_resume(request, config)
        if self._register_tools is not None:
            config = replace(config, tools=self._register_tools(request, config))
        prompted = self._session_skill_offers(agent, resume, request.previous)
        prompt = await self._prepare_input(
            request,
            config,
            handoff_context,
            fresh_session=(resume is None),
            history=history,
            prompted=prompted,
        )
        work, work_items = self._work_observer(request, on_work_step)
        delivered: list[str] = [request.key]
        result = await self._invoke(
            request,
            config,
            prompt,
            resume,
            draft=draft,
            work=work,
            prompted=prompted,
            delivered=delivered,
        )
        self._prompted_skills[agent] = (
            result.session_id or resume or "",
            frozenset(prompted),
        )
        status, detail, quota = _outcome_terminal(result)
        try:
            observations, record_gaps = await self._record_observations(
                agent, config, result, tuple(dict.fromkeys(delivered))
            )
        except (OSError, RuntimeError, SQLiteError, ValueError) as error:
            detail = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
            return HarnessTurnOutcome(
                HarnessOutcomeStatus.UNKNOWN,
                config.harness.value,
                session_id=result.session_id,
                provider_turn_id=result.provider_turn_id,
                input_keys=tuple(dict.fromkeys(delivered)),
                work_steps=tuple(work_items.values()),
                detail=f"Provider record evidence unavailable: {detail}",
            )
        if record_gaps and not observations:
            return HarnessTurnOutcome(
                HarnessOutcomeStatus.UNKNOWN,
                config.harness.value,
                session_id=result.session_id,
                provider_turn_id=result.provider_turn_id,
                input_keys=tuple(dict.fromkeys(delivered)),
                work_steps=tuple(work_items.values()),
                detail=f"Provider record evidence unavailable: {record_gaps[0].detail}",
                projection_gaps=record_gaps,
            )
        return HarnessTurnOutcome(
            status,
            config.harness.value,
            session_id=result.session_id,
            provider_turn_id=result.provider_turn_id,
            input_keys=tuple(dict.fromkeys(delivered)),
            observations=observations,
            work_steps=tuple(work_items.values()),
            detail=detail,
            quota=quota,
            projection_gaps=record_gaps,
        )

    async def _record_observations(
        self,
        agent: UUID,
        config: HostHarnessConfig,
        result: HostHarnessOutcome,
        delivered: tuple[str, ...],
    ) -> tuple[tuple[TurnObservation, ...], tuple[ProjectionGap, ...]]:
        session_id = result.session_id
        if session_id is None:
            return (), ()
        keys = await asyncio.to_thread(self._record_keys, agent)
        source = ExternalRecordSource(
            config.harness.value,  # pyright: ignore[reportArgumentType]
            config.provider_home,
            config.workspace,
        )
        scan = await asyncio.to_thread(
            scan_external_record,
            source,
            session_id,
            keys,
            now=self._clock.now(),
            writer_alive=False,
        )
        wanted = set(delivered)
        return (
            tuple(
                observation
                for observation in scan.turns
                if observation.input_keys and wanted & set(observation.input_keys)
            ),
            scan.gaps,
        )

    def _record_keys(self, agent: UUID) -> tuple[str, ...]:
        from services.agent_runner.agent_host.invocation.settlement.delivery_store import (
            read_delivery_batches,
        )

        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            batches = read_delivery_batches(conn)
            rows = object_sequence(
                conn.execute("SELECT inbox_operation_id FROM host_inbox").fetchall()
            )
        keys = list(batches)
        for row in rows:
            match row:
                case (str() as operation,):
                    keys.append(operation)
                case _:
                    raise ValueError("Malformed inbox operation row")
        return tuple(dict.fromkeys(keys))

    def _session_skill_offers(
        self, agent: UUID, session_id: str | None, previous: object | None
    ) -> set[str]:
        del previous
        if session_id is None:
            return set()
        offers = self._prompted_skills.get(agent)
        return set(offers[1] if offers is not None and offers[0] == session_id else ())

    def _read_steps(self, agent: UUID) -> AgentSteps:
        try:
            with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
                return read_agent_steps(conn)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return EMPTY_STEPS

    async def _member_prompt(
        self,
        request: HarnessTurn,
        config: HostHarnessConfig,
        fact: object,
        policy: TimestampPolicy,
    ) -> tuple[list[object], str, str]:
        from base.agents.inbox.sqlite_store import HostInboundFact

        if not isinstance(fact, HostInboundFact):
            raise TypeError("Inbound fact was not a committed inbox row")
        raw_content = await _expand_slash(
            inbound_content(fact),
            "chat" if fact.kind in CHAT_INBOUND_KINDS else fact.kind,
            config,
            self._load_skills,
        )
        files = inbound_attachments(fact.payload_json)
        if fact.kind not in CHAT_INBOUND_KINDS or (not raw_content.strip() and not files):
            raise HostTurnNotSubmittedError("Host harness accepts text chat input")
        source = inbound_source(fact)
        quoted = quoted_context(raw_content, host_chat_quote(fact.payload_json))
        content = await asyncio.to_thread(
            self._render_inbound,
            request,
            fact,
            quoted,
            policy,
            source,
            attachment_notice(files),
        )
        if fact.kind == HARNESS_HANDOFF_KIND:
            content = ""
        images = await self._inline_images(request, fact, config.harness, files)
        blocks: list[object] = []
        if content.strip():
            blocks.append(_text_block(content))
        blocks.extend(images)
        return blocks, raw_content, source

    async def _steps_context(
        self, request: HarnessTurn, config: HostHarnessConfig, handoff: str | None, *, fresh: bool
    ) -> str | None:
        if not (
            (handoff is not None or fresh)
            and not request.opening_notes
            and config.display_to_user
            and (config.tools is None or config.tools.may_set_steps)
        ):
            return None
        steps = await asyncio.to_thread(self._read_steps, request.agent)
        rendered = steps_context_text(steps)
        return None if not rendered else f"{rendered}\n\n{STEPS_COMPACT_REMINDER}"

    @staticmethod
    def _typed_blocks(blocks: list[object], lead: str) -> tuple[InputBlock, ...]:
        typed: list[InputBlock] = []
        for index, block in enumerate(blocks):
            match block:
                case TextBlock() as text_block:
                    if index == 0 and lead:
                        typed.append(TextBlock(f"{lead}\n\n{text_block.text}"))
                    else:
                        typed.append(text_block)
                case ImageBlock() as image:
                    typed.append(image)
                case _:
                    raise TypeError("Host harness input block is not text or an image")
        if lead and (not blocks or not isinstance(blocks[0], TextBlock)):
            typed.insert(0, TextBlock(lead))
        return tuple(typed)

    async def _prepare_input(
        self,
        request: HarnessTurn,
        config: HostHarnessConfig,
        handoff: str | None = None,
        *,
        fresh_session: bool = False,
        history: tuple[str, ...] = (),
        prompted: set[str] | None = None,
    ) -> HarnessInput:
        blocks: list[object] = []
        raw_texts: list[str] = []
        first_source = ""
        policy = TimestampPolicy.off() if self._timestamps is None else self._timestamps.policy()
        for fact in request.members:
            member_blocks, raw_content, source = await self._member_prompt(
                request, config, fact, policy
            )
            if not first_source:
                first_source = source
            blocks.extend(member_blocks)
            raw_texts.append(raw_content)
        raw = "\n\n".join(raw_texts)
        now = self._clock.now()
        notes = await compose_external_context(
            request,
            config,
            raw,
            first_source,
            host_name=self._writes.node.local_node,
            clock=self._clock,
            fresh_session=fresh_session,
            history=history,
            prompted=prompted,
            now=now,
            inputs=policy,
        )
        steps_context = await self._steps_context(request, config, handoff, fresh=fresh_session)
        lead = _turn_notes(
            policy=policy,
            now=now,
            notes=notes,
            opening=request.opening_notes,
            handoff_context=handoff,
            steps_context=steps_context,
        )
        return HarnessInput(request.key, self._typed_blocks(blocks, lead))

    def _render_inbound(
        self,
        request: HarnessTurn,
        fact: object,
        content: str,
        policy: TimestampPolicy,
        source: str,
        attachment: str | None,
    ) -> str:
        from base.agents.inbox.sqlite_store import HostInboundFact

        if not isinstance(fact, HostInboundFact):
            raise TypeError("Inbound fact was not a committed inbox row")
        receipt = fact.receipt
        created_at = None
        if policy.timestamps_enabled:
            with self._writes.local_turn_transaction(receipt.agent, write=False) as (conn, _):
                created_at = inbound_received_at(conn, receipt.inbox_id)
        rendered, _offset = inbox_text(
            content,
            source,
            inputs=policy,
            created_at=created_at,
            peer=inbound_peer_for(source, request.sender_lookup, fact),
            attachment=attachment,
        )
        return rendered

    def _steering(
        self,
        request: HarnessTurn,
        config: HostHarnessConfig,
        prompted: set[str],
        delivered: list[str],
    ) -> ProviderChatSteering | None:
        steering = request.steering
        if steering is None:
            return None

        offers: dict[str, set[str]] = {}

        async def prepare() -> HarnessInput | None:
            entry = steering.reserve()
            if entry is None:
                return None
            try:
                candidate = set(prompted)
                if any(
                    fact.kind == "chat" and is_compact_composer_command(inbound_content(fact))
                    for fact in entry.members
                ):
                    steering.reject(entry.key)
                    return None
                prompt = await self._prepare_input(
                    replace(entry, sender_lookup=request.sender_lookup),
                    config,
                    prompted=candidate,
                )
                offers[prompt.key] = candidate - prompted
                delivered.append(entry.key)
                return prompt
            except HostTurnNotSubmittedError:
                steering.reject(entry.key)
                return None

        def accepted(key: str) -> None:
            steering.acknowledge(key)
            prompted.update(offers.pop(key, ()))

        return ProviderChatSteering(steering.wake, prepare, accepted, steering.reject)

    def _work_observer(
        self,
        request: HarnessTurn,
        on_work_step: Callable[[TimelineItem, int | None], None] | None,
    ) -> tuple[ProviderWorkSteps, dict[str, TimelineItem]]:
        del request
        items: dict[str, TimelineItem] = {}
        work: ProviderWorkSteps | None = None

        async def publish(step: TimelineItem) -> None:
            items[step.item_id] = step
            if on_work_step is not None:
                ordinal = None if work is None else work.ordinal_of(step.item_id)
                on_work_step(step, ordinal)

        work = ProviderWorkSteps(publish, clock=self._clock.now)
        return work, items

    async def _inline_images(
        self,
        request: HarnessTurn,
        fact: object,
        harness: Harness,
        files: list[AttachmentInfo],
    ) -> tuple[ImageBlock, ...]:
        eligible = tuple(
            file
            for file in files
            if file.content_type in IMAGE_MIME_TYPES and file.size <= MAX_IMAGE_BYTES
        )
        if not eligible:
            return ()
        return await asyncio.to_thread(self._read_claim_images, request, fact, eligible, harness)

    def _read_claim_images(
        self,
        request: HarnessTurn,
        fact: object,
        files: tuple[AttachmentInfo, ...],
        harness: Harness,
    ) -> tuple[ImageBlock, ...]:
        from base.agents.inbox.sqlite_store import HostInboundFact, read_inbound_fact

        if not isinstance(fact, HostInboundFact):
            raise TypeError("Inbound fact was not a committed inbox row")
        remaining = min(MAX_INPUT_IMAGE_BYTES, MAX_BLOCK_BYTES * 3 // 8)
        if harness is Harness.ANTIGRAVITY:
            remaining = min(remaining, MAX_SCAN_BYTES // 2)
        with self._writes.local_turn_transaction(request.agent, write=False) as (conn, state):
            if not state.writable:
                raise HostTurnNotSubmittedError("The attachment claim changed before delivery")
            current = read_inbound_fact(conn, request.agent, fact.receipt.inbox_id)
            if current is None or current != fact:
                raise HostTurnNotSubmittedError("The inbox input changed before delivery")
            blocks: list[ImageBlock] = []
            for file in files:
                if file.size > remaining:
                    continue
                data = read_claimed_attachment(conn, file)
                if image_dimensions_from_bytes(data, expected_mime=file.content_type) is not None:
                    blocks.append(ImageBlock(file.content_type, base64.b64encode(data).decode()))
                    remaining -= file.size
        return tuple(blocks)

    async def _invoke(
        self,
        request: HarnessTurn,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        *,
        draft: VisibleDraft | None,
        work: ProviderWorkSteps,
        prompted: set[str],
        delivered: list[str],
    ) -> HostHarnessOutcome:
        agent = request.agent
        steering = self._steering(request, config, prompted, delivered)
        prepare_input = (
            partial(self._with_quota_warnings, request.quota_warnings)
            if request.quota_warnings
            else None
        )
        window = WindowRequest(
            partial(
                render_external_window,
                request,
                config,
                host_name=self._writes.node.local_node,
                clock=self._clock,
                inputs=TimestampPolicy.off()
                if self._timestamps is None
                else self._timestamps.policy(),
            ),
            prefilled=resume is None,
        )
        deliver = (
            partial(
                self._agy.run,
                request,
                config,
                input,
                drafts=ProviderReplyDrafts(config.harness, draft),
            )
            if config.harness is Harness.ANTIGRAVITY
            else partial(self._cli.run, agent, config, input, draft=draft)
        )
        result = await deliver(
            resume, work=work, steering=steering, prepare_input=prepare_input, window=window
        )
        if resume is not None and result.status == "resume_mismatch":
            return await deliver(
                None, work=work, steering=steering, prepare_input=prepare_input, window=window
            )
        return result

    def _with_quota_warnings(
        self, notes: tuple[QuotaWarningNote, ...], entry: HarnessInput
    ) -> HarnessInput:
        now = self._clock.now()
        active = "\n\n".join(
            inbox_text(
                note.text,
                "system:subscription_quota",
                inputs=TimestampPolicy.off(),
                created_at=None,
                peer=None,
            )[0]
            for note in notes
            if note.resets_at > now
        )
        return entry.with_lead_text(lambda text: f"{text}\n\n{active}") if active else entry

    def interrupt(self, agent: UUID) -> bool:
        """Ask the agent's resident CLI to end its turn in band; False leaves the turn to cancel."""
        return self._cli.interrupt(agent) or self._agy.interrupt(agent)

    def context_usage(self, agent: UUID) -> ContextUsage | None:
        return self._context_usage.get(agent)

    @property
    def context_usage_store(self) -> ContextUsageStore:
        return self._context_usage

    def stopped_work(self, agent: UUID) -> tuple[str, ...]:
        """The background work a stop ended under the agent's turn, taken once for its note."""
        return self._cli.stopped_work(agent) or self._agy.stopped_work(agent)

    def schedule_work(self, agent: UUID) -> tuple[BackgroundItem, ...]:
        return self._cli.schedule_work(agent) or self._agy.schedule_work(agent)

    async def quiesce_frozen(self, agent: UUID) -> None:
        await self._cli.quiesce(agent)
        await self._agy.quiesce(agent)

    async def quiesce_frozen_residents(self) -> None:
        await self._cli.sweep()
        await self._agy.sweep()

    async def retire(self, agent: UUID) -> None:
        _ = await self._retire(agent)

    async def _retire(self, agent: UUID) -> bool:
        """Close the Agent's resident providers; True when no resident writer may survive."""
        await self._cli.retire(agent)
        return await self._agy.retire(agent)

    async def isolate_writer(self, agent: UUID) -> bool:
        """Writer isolation before a live recovery: retire residents, reap recorded processes."""
        retired = await self._retire(agent)
        return await asyncio.to_thread(self._fence.isolate, agent) and retired

    def isolate_startup_writer(self, agent: UUID) -> bool:
        """Writer isolation on daemon startup: reap the previous daemon's provider processes."""
        if not self._fence.isolate(agent):
            return False
        _ = self.recover_startup(agent)
        return True

    async def close(self) -> None:
        await self._cli.close()
        await self._agy.close()

    def recover_startup(self, agent: UUID) -> bool:
        config = self._configs.get(agent)
        if config is None or config.harness is not Harness.ANTIGRAVITY or agent in self._agy:
            return False
        return self._writer.retire_stale_writer(agent)

    async def reconcile_agy_turn(
        self,
        agent: UUID,
        inbox_id: int,
        *,
        user: str,
        decided_at: datetime,
        session_id: str | None = None,
        dry_run: bool = False,
    ) -> tuple[HostTurnRecord, str]:
        config = self._configs[agent]
        if config.harness is not Harness.ANTIGRAVITY:
            raise ValueError("Antigravity interruption requires an Antigravity agent")
        interruption, resolved_session = await asyncio.to_thread(
            prepare_agy_interruption,
            self._writes,
            agent,
            inbox_id,
            user=user,
            decided_at=decided_at,
            session_id=session_id,
        )
        if not dry_run and agent in self._agy:
            await self.retire(agent)

        def verify_isolation(request: AgyTurnInterruption) -> str:
            if not dry_run and agent in self._agy:
                raise ValueError("Antigravity resident is still active in this process")
            return agy_isolation_digest(
                request.agent,
                request.writer,
                request.writer_inbox_id,
                request.inbox_id,
                request.operation_id,
            )

        run = dry_run_unknown_agy_turn if dry_run else interrupt_unknown_agy_turn
        settled = await asyncio.to_thread(
            run, self._writes, interruption, verify_isolation=verify_isolation
        )
        return settled, resolved_session


def _text_block(text: str) -> object:
    from base.lm.harness.delivery import TextBlock

    return TextBlock(text)


def _turn_notes(
    *,
    policy: TimestampPolicy,
    now: datetime,
    notes: list[HumanMessage],
    opening: tuple[HumanMessage, ...],
    handoff_context: str | None,
    steps_context: str | None,
) -> str:
    if handoff_context is not None:
        notes.append(note(handoff_context, NoteTag.HARNESS_SWITCH, now=now, inputs=policy))
    if steps_context is not None:
        notes.append(note(steps_context, NoteTag.CONTEXT, now=now, inputs=policy))
    return text_input((*opening, *notes), "")
