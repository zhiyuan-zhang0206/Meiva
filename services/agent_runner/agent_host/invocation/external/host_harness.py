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
from base.agents.inbox.host_write import AgentFrozenError, NotCurrentHostError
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
from base.lm.attach.files import image_dimensions_from_bytes
from base.lm.harness import HarnessInput, HarnessQuotaExhaustedError, ImageBlock
from base.lm.harness.antigravity.transcript.input_store import MAX_SCAN_BYTES
from base.lm.harness.claude import OAUTH_TOKEN_ENV
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.delivery import IMAGE_MIME_TYPES, MAX_IMAGE_BYTES, MAX_INPUT_IMAGE_BYTES
from base.lm.harness.session import BackgroundItem
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from base.log import logger
from meiva.input_composer.compose import inbox_text, note, text_input
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_claims import require_running_claim
from services.agent_runner.agent_host.invocation.host_turn_store import (
    has_turn_schema,
    latest_turn,
    steered_turns,
    write_work_step,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    CHAT_INBOUND_KINDS,
    HARNESS_HANDOFF_KIND,
    ExternalHarnessHandoff,
    HostAgyStopWithoutProjectionError,
    HostTurnContractError,
    HostTurnInput,
    HostTurnInterruptedError,
    HostTurnNotSubmittedError,
    HostTurnOutcomeUnknownError,
    HostTurnRecord,
    HostTurnResult,
    QuotaWarningNote,
    inbound_content,
    inbound_peer,
    inbound_received_at,
    inbound_source,
)
from services.agent_runner.agent_host.invocation.provider.agy_record import (
    AgyHostRecord,
    read_agy_input_timestamp,
    read_agy_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.claude_record import (
    ClaudeHostRecord,
    read_claude_input_timestamp,
    read_claude_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.codex_record import (
    CodexHostRecord,
    find_codex_input_turn,
    read_codex_input_timestamp,
    read_codex_reply_with_work,
)
from services.agent_runner.agent_host.invocation.provider.context_window import WindowRequest
from services.agent_runner.agent_host.invocation.provider.host_turn import (
    HostHarnessConfig,
    HostHarnessOutcome,
    ProviderChatSteering,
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
from .host_record import (
    check_identity,
    read_external_reply_blocks,
    verified_result,
)
from .host_residents import CliTurnObserver, HostResidents
from .host_turn_interruption import (
    AgyTurnInterruption,
    agy_isolation_digest,
    dry_run_unknown_agy_turn,
    interrupt_unknown_agy_turn,
    prepare_agy_interruption,
)
from .host_writer_fence import WriterFence
from .input_context import compose_external_context, render_external_window
from .reply import public_reply, public_reply_blocks
from .resident_policy import ResidentPolicy

# meiva:link base/lm/harness/docs/host-turn.md


def _require_completed(result: HostHarnessOutcome, resume: str | None) -> None:
    """Raise the typed host-turn failure for any provider outcome but a verifiable completion."""
    if result.status == "quota_exhausted" and result.quota is not None:
        raise result.quota
    if result.status == "auth_failed":
        logger.warning("Provider authentication failed; the turn failed as not submitted")
    if result.status in ("not_submitted", "auth_failed", "resume_mismatch"):
        raise HostTurnNotSubmittedError(result.detail or "Provider startup failed")
    if result.status == "interrupted":
        raise HostTurnInterruptedError(result.detail or "The provider ended the turn on request")
    if result.status == "unsealed_stop":
        detail = "Antigravity stopped without a verifiable native projection"
        if resume is not None and result.session_id == resume:
            raise HostAgyStopWithoutProjectionError(detail)
        raise HostTurnOutcomeUnknownError(detail)
    if result.status != "completed":
        raise HostTurnOutcomeUnknownError(result.detail or "Provider outcome is unknown")
    if result.session_id is None:
        raise HostTurnContractError("Provider completed a turn without a session identity")


class HostHarnessAdapter:
    def __init__(
        self,
        configs: Mapping[UUID, HostHarnessConfig],
        writes: HostLocalWrites,
        *,
        clock: Clock,
        register_tools: Callable[[HostTurnInput, HostHarnessConfig], HostToolLaunch] | None = None,
        load_skills: SkillLoader | None = None,
        fence: WriterFence | None = None,
        resident_policy: ResidentPolicy | None = None,
        observe_cli_turn: CliTurnObserver | None = None,
        timestamps: TimestampSource | None = None,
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
        self._cli = HostResidents(
            writes, clock, policy=resident_policy, record_writer=self._fence.record
        )
        self._cli.on_cli_turn = observe_cli_turn
        self._agy = HostAgyResidents(
            writes, clock, self._writer, self._fence.record, policy=resident_policy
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
        self, request: HostTurnInput, config: HostHarnessConfig
    ) -> tuple[str | None, str | None, tuple[str, ...]]:
        previous, handoff = request.previous, config.external_handoff
        if previous is None:
            if handoff is not None:
                raise HostTurnNotSubmittedError("The external handoff has no completed source turn")
            return None, None, ()
        provider_home = config.record_provider_home(previous.harness)
        if provider_home is None:
            raise HostTurnNotSubmittedError(
                "The confirmed provider session belongs to a different harness"
            )
        if previous.harness == config.harness.value:
            blocks = await asyncio.to_thread(
                read_external_reply_blocks, provider_home, config.workspace, previous
            )
            reply = public_reply_blocks(blocks, previous.reply_mode or "naive")
            return previous.session_id, None, () if reply is None else (reply,)
        receipt = request.inbound.receipt
        if (
            handoff is None
            or not handoff.matches_result(previous)
            or receipt.inbox_id <= handoff.inbox_id
        ):
            raise HostTurnNotSubmittedError("The input is outside the external handoff boundary")
        try:
            _ = await asyncio.to_thread(
                read_external_reply_blocks, provider_home, config.workspace, previous
            )
        except (OSError, RuntimeError, ValueError) as error:
            raise HostTurnNotSubmittedError(
                "The source provider seal cannot be verified"
            ) from error
        return None, None if request.opening_notes else _external_handoff_context(handoff), ()

    async def run_turn(
        self,
        request: HostTurnInput,
        *,
        draft: VisibleDraft | None = None,
        on_work_step: Callable[[], None] | None = None,
    ) -> HostTurnResult:
        inbound = request.inbound
        config = self._configs[inbound.receipt.agent]
        _require_managed_subscription(config)
        resume, handoff_context, history = await self._prepare_resume(request, config)
        if self._register_tools is not None:
            config = replace(config, tools=self._register_tools(request, config))
        prompted = self._session_skill_offers(inbound.receipt.agent, resume, request.previous)
        prompt = await self._prepare_input(
            request,
            config,
            handoff_context,
            fresh_session=(resume is None),
            history=history,
            prompted=prompted,
        )
        work = self._work_observer(request, on_work_step)
        result = await self._invoke(
            request, config, prompt, resume, draft=draft, work=work, prompted=prompted
        )
        _require_completed(result, resume)
        try:
            verified = await self._verified_turns(config, result, request)
            self._prompted_skills[inbound.receipt.agent] = (
                verified.session_id,
                frozenset(prompted),
            )
            return verified
        except HarnessQuotaExhaustedError:
            raise
        except (OSError, RuntimeError, ValueError) as error:
            detail = f"{type(error).__name__}: {error}"
            raise HostTurnContractError(f"Provider completion is unverifiable: {detail}") from error

    def _session_skill_offers(
        self, agent: UUID, session_id: str | None, previous: HostTurnResult | None
    ) -> set[str]:
        if session_id is None or previous is None:
            return set()
        offers = self._prompted_skills.get(agent)
        return set(
            offers[1]
            if offers is not None and offers[0] == session_id
            else previous.recommended_skills
        )

    async def _verified_turns(
        self,
        config: HostHarnessConfig,
        result: HostHarnessOutcome,
        request: HostTurnInput,
    ) -> HostTurnResult:
        input_key = request.inbound.receipt.inbox_operation_id
        verified = await asyncio.to_thread(verified_result, config, result, input_key)
        if steering := request.steering:
            for outcome in (result, *result.following):
                _require_completed(outcome, None)
                keys = outcome.input_keys or (input_key,)
                proof = (
                    verified
                    if outcome is result
                    else await asyncio.to_thread(verified_result, config, outcome, keys[0])
                )
                for key in keys:
                    steering.results[key] = (
                        proof if key == keys[-1] else proof.model_copy(update={"reply_ref": None})
                    )
            return steering.results[input_key]
        return verified

    def _read_steps(self, agent: UUID) -> AgentSteps:
        try:
            with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
                return read_agent_steps(conn)
        except (NotCurrentHostError, OSError, SQLiteError, ValueError):
            return EMPTY_STEPS

    async def _prepare_input(
        self,
        request: HostTurnInput,
        config: HostHarnessConfig,
        handoff: str | None = None,
        *,
        fresh_session: bool = False,
        history: tuple[str, ...] = (),
        prompted: set[str] | None = None,
    ) -> HarnessInput:
        inbound = request.inbound
        raw_content = await _expand_slash(
            inbound_content(inbound),
            "chat" if inbound.kind in CHAT_INBOUND_KINDS else inbound.kind,
            config,
            self._load_skills,
        )
        files = inbound_attachments(inbound.payload_json)
        if inbound.kind not in CHAT_INBOUND_KINDS or (not raw_content.strip() and not files):
            raise HostTurnNotSubmittedError("Host harness accepts text chat input")
        policy = TimestampPolicy.off() if self._timestamps is None else self._timestamps.policy()
        source = inbound_source(inbound)
        content = await asyncio.to_thread(
            self._render_inbound,
            request,
            quoted_context(raw_content, host_chat_quote(inbound.payload_json)),
            policy,
            source,
            attachment_notice(files),
        )
        now = self._clock.now()
        notes = await compose_external_context(
            request,
            config,
            raw_content,
            source,
            host_name=self._writes.node.local_node,
            clock=self._clock,
            fresh_session=fresh_session,
            history=history,
            prompted=prompted,
            now=now,
            inputs=policy,
        )
        images = await self._inline_images(request, config.harness, files)
        steps_context: str | None = None
        if (
            (handoff is not None or fresh_session)
            and not request.opening_notes
            and config.display_to_user
            and (config.tools is None or config.tools.may_set_steps)
        ):
            steps = await asyncio.to_thread(self._read_steps, inbound.receipt.agent)
            if rendered := steps_context_text(steps):
                steps_context = f"{rendered}\n\n{STEPS_COMPACT_REMINDER}"
        return _host_input(
            inbound.receipt.inbox_operation_id,
            "" if inbound.kind == HARNESS_HANDOFF_KIND else content,
            policy=policy,
            now=now,
            notes=notes,
            opening=request.opening_notes,
            images=images,
            handoff_context=handoff,
            steps_context=steps_context,
        )

    def _render_inbound(
        self,
        request: HostTurnInput,
        content: str,
        policy: TimestampPolicy,
        source: str,
        attachment: str | None,
    ) -> str:
        inbound = request.inbound
        receipt = inbound.receipt
        created_at = None
        if policy.timestamps_enabled:
            with self._writes.local_turn_transaction(receipt.agent, write=False) as (conn, _):
                created_at = inbound_received_at(conn, receipt.inbox_id)
        rendered, _offset = inbox_text(
            content,
            source,
            inputs=policy,
            created_at=created_at,
            peer=inbound_peer(source, request),
            attachment=attachment,
        )
        return rendered

    def _steering(
        self, request: HostTurnInput, config: HostHarnessConfig, prompted: set[str]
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
                prompt = await self._prepare_input(
                    replace(entry, sender_lookup=request.sender_lookup), config, prompted=candidate
                )
                offers[prompt.key] = candidate - prompted
                return prompt
            except HostTurnNotSubmittedError:
                steering.reject(entry.inbound.receipt.inbox_operation_id)
                return None

        def accepted(key: str) -> None:
            steering.acknowledge(key)
            prompted.update(offers.pop(key, ()))

        return ProviderChatSteering(steering.wake, prepare, accepted, steering.reject)

    def _work_observer(
        self, request: HostTurnInput, on_work_step: Callable[[], None] | None
    ) -> ProviderWorkSteps:
        unavailable = False
        work: ProviderWorkSteps | None = None

        async def publish(step: TimelineItem) -> None:
            nonlocal unavailable
            if unavailable:
                return
            ordinal = None if work is None else work.ordinal_of(step.item_id)
            try:
                changed = await asyncio.to_thread(self._write_work, request, step, ordinal)
            except (AgentFrozenError, NotCurrentHostError, OSError, SQLiteError, ValueError):
                unavailable = True
                logger.warning("Host could not record a Chat work step")
                return
            if changed and on_work_step is not None:
                on_work_step()

        work = ProviderWorkSteps(publish, clock=self._clock.now)
        return work

    def _write_work(
        self, request: HostTurnInput, step: TimelineItem, ordinal: int | None = None
    ) -> bool:
        receipt = request.inbound.receipt
        with self._writes.local_turn_transaction(receipt.agent, write=True) as (conn, state):
            if not state.writable:
                raise NotCurrentHostError("Chat work step requires the current host claim")
            _ = require_running_claim(conn, request)
            return write_work_step(conn, receipt.inbox_id, step, ordinal=ordinal)

    async def _inline_images(
        self, request: HostTurnInput, harness: Harness, files: list[AttachmentInfo]
    ) -> tuple[ImageBlock, ...]:
        eligible = tuple(
            file
            for file in files
            if file.content_type in IMAGE_MIME_TYPES and file.size <= MAX_IMAGE_BYTES
        )
        if not eligible:
            return ()
        return await asyncio.to_thread(self._read_claim_images, request, eligible, harness)

    def _read_claim_images(
        self, request: HostTurnInput, files: tuple[AttachmentInfo, ...], harness: Harness
    ) -> tuple[ImageBlock, ...]:
        # meiva:link base/docs/entry-points.md
        remaining = min(MAX_INPUT_IMAGE_BYTES, MAX_BLOCK_BYTES * 3 // 8)
        if harness is Harness.ANTIGRAVITY:
            remaining = min(remaining, MAX_SCAN_BYTES // 2)
        with self._writes.local_turn_transaction(request.inbound.receipt.agent, write=False) as (
            conn,
            state,
        ):
            if not state.writable:
                raise HostTurnNotSubmittedError("The attachment claim changed before delivery")
            _ = require_running_claim(conn, request)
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
        request: HostTurnInput,
        config: HostHarnessConfig,
        input: HarnessInput,
        resume: str | None,
        *,
        draft: VisibleDraft | None,
        work: ProviderWorkSteps,
        prompted: set[str],
    ) -> HostHarnessOutcome:
        agent, steering = request.inbound.receipt.agent, self._steering(request, config, prompted)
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
        operator: str,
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
            operator=operator,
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

    def prove_startup_completion(
        self, agent: UUID, previous: HostTurnResult | None, input_key: str
    ) -> HostTurnResult | None:
        config = self._configs.get(agent)
        if config is None:
            return None
        prev = previous if previous and previous.harness == config.harness.value else None
        if config.harness is Harness.CLAUDE_CODE:
            sid = prev.session_id if prev is not None else key_uuid(f"host-session:{input_key}")
            return self.prove_reconciliation(agent, sid, None, input_key)
        if config.harness is Harness.CODEX and prev is not None:
            turn = find_codex_input_turn(config.provider_home, prev.session_id, input_key)
            return self.prove_reconciliation(agent, prev.session_id, turn, input_key)
        return None

    def prove_reconciliation(
        self, agent: UUID, session_id: str, provider_turn_id: str | None, input_key: str
    ) -> HostTurnResult:
        config = self._configs[agent]
        if config.harness not in (Harness.CODEX, Harness.CLAUDE_CODE):
            raise ValueError("This harness requires a retained live terminal witness")
        keys = self._reconciliation_keys(agent, input_key)
        outcome = HostHarnessOutcome(
            "completed", session_id, provider_turn_id=provider_turn_id, input_keys=keys
        )
        result = verified_result(config, outcome, input_key, recovery=True)
        if provider_turn_id is not None and result.provider_turn_id != provider_turn_id:
            raise ValueError("Provider record belongs to a different turn")
        return result

    def _reconciliation_keys(self, agent: UUID, input_key: str) -> tuple[str, ...]:
        with self._writes.local_turn_transaction(agent, write=False) as (conn, _):
            root = latest_turn(conn) if has_turn_schema(conn) else None
            if root is None or root.inbox_operation_id != input_key:
                return ()
            return (
                input_key,
                *(turn.inbox_operation_id for turn in steered_turns(conn, root.inbox_id)),
            )

    async def read_reply(self, agent: UUID, result: HostTurnResult) -> str:
        config = self._configs[agent]
        provider_home = config.record_provider_home(result.harness)
        if provider_home is None or result.reply_ref != result.evidence_ref:
            raise RuntimeError("The provider reply reference is inconsistent with the turn")
        blocks = await asyncio.to_thread(
            read_external_reply_blocks, provider_home, config.workspace, result
        )
        body = public_reply_blocks(blocks, result.reply_mode or "naive")
        if body is None:
            raise ValueError("Provider record does not carry a public reply")
        return body

    def read_input_timestamp(self, agent: UUID, result: HostTurnResult, key: str) -> str | None:
        config = self._configs.get(agent)
        if config is None:
            return None
        provider_home = config.record_provider_home(result.harness)
        if provider_home is None:
            return None
        if result.harness == "antigravity":
            agy = AgyHostRecord.model_validate_json(result.evidence_ref)
            check_identity(result, agy.session_id, agy.turn_id)
            if agy.provider_status != result.provider_status:
                return None
            return read_agy_input_timestamp(provider_home, agy, key)
        if result.harness == "codex":
            codex = CodexHostRecord.model_validate_json(result.evidence_ref)
            check_identity(result, codex.session_id, codex.turn_id)
            return read_codex_input_timestamp(provider_home, codex, key)
        claude = ClaudeHostRecord.model_validate_json(result.evidence_ref)
        check_identity(result, claude.session_id, claude.turn_id)
        return read_claude_input_timestamp(provider_home, config.workspace, claude, key)

    def read_work_steps(
        self, agent: UUID, result: HostTurnResult, inbox_operation_id: str
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        config = self._configs.get(agent)
        if config is None or result.reply_ref not in (None, result.evidence_ref):
            return None
        provider_home = config.record_provider_home(result.harness)
        if provider_home is None:
            return None
        public_text = partial(public_reply, mode=result.reply_mode or "naive")
        if result.harness == "codex":
            codex = CodexHostRecord.model_validate_json(result.evidence_ref)
            check_identity(result, codex.session_id, codex.turn_id)
            return read_codex_reply_with_work(
                provider_home, codex, inbox_operation_id, public_text=public_text
            )
        if result.harness == "antigravity":
            agy = AgyHostRecord.model_validate_json(result.evidence_ref)
            check_identity(result, agy.session_id, agy.turn_id)
            if agy.provider_status != result.provider_status:
                return None
            return read_agy_reply_with_work(
                provider_home,
                agy,
                inbox_operation_id,
                project_reply=partial(public_reply_blocks, mode=result.reply_mode or "naive"),
            )
        if result.harness != "claude_code":
            return None
        claude = ClaudeHostRecord.model_validate_json(result.evidence_ref)
        check_identity(result, claude.session_id, claude.turn_id)
        return read_claude_reply_with_work(
            provider_home,
            config.workspace,
            claude,
            inbox_operation_id,
            public_text=public_text,
        )


def _host_input(
    key: str,
    content: str,
    *,
    images: tuple[ImageBlock, ...],
    policy: TimestampPolicy,
    now: datetime,
    notes: list[HumanMessage],
    opening: tuple[HumanMessage, ...],
    handoff_context: str | None = None,
    steps_context: str | None = None,
) -> HarnessInput:
    if handoff_context is not None:
        notes.append(note(handoff_context, NoteTag.HARNESS_SWITCH, now=now, inputs=policy))
    if steps_context is not None:
        notes.append(note(steps_context, NoteTag.CONTEXT, now=now, inputs=policy))
    return HarnessInput.of(key, text_input((*opening, *notes), content), images)


def _require_managed_subscription(config: HostHarnessConfig) -> None:
    if config.managed_claude_credentials and not config.environ.get(OAUTH_TOKEN_ENV):
        raise HostTurnNotSubmittedError("The authorized Claude subscription is unavailable")


def _external_handoff_context(handoff: ExternalHarnessHandoff) -> str:
    who = "the same Agent" if handoff.alias is None else f"Agent #{handoff.alias}"
    return f"Continue as {who} in a new provider session. Use the existing workspace and memory for any background needed by the new request below. Earlier turns are already recorded. Do not repeat them."
