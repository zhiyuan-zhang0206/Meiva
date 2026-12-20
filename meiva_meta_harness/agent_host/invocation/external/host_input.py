from __future__ import annotations

import asyncio
import base64
from datetime import datetime
from sqlite3 import Error as SQLiteError
from uuid import UUID

from base.agents.messages.timestamp_policy import TimestampPolicy, TimestampSource
from base.agents.prompt.compose import inbox_text, note
from base.agents.to_user.steps.model import EMPTY_STEPS, AgentSteps
from base.agents.to_user.steps.render import STEPS_COMPACT_REMINDER, steps_context_text
from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.quote import host_chat_quote, quoted_context
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.api_contracts.harness.values import AttachmentInfo, NoteTag
from base.clock import Clock
from base.host.boundary.image_probe import verified_image_dimensions
from meiva_meta_harness.agent_host.invocation.host_local import (
    CHAT_INBOUND_KINDS,
    HARNESS_HANDOFF_KIND,
    HarnessTurn,
    HostLocalWrites,
    QuotaWarningNote,
    inbound_content,
    inbound_peer_for,
    inbound_received_at,
    inbound_source,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from meiva_meta_harness.domain.to_user.steps.host_store import read_agent_steps
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    attachment_notice,
    inbound_attachments,
    read_claimed_attachment,
)
from meiva_meta_harness.harness.antigravity.transcript.input_store import MAX_SCAN_BYTES
from meiva_meta_harness.harness.delivery import (
    IMAGE_MIME_TYPES,
    MAX_IMAGE_BYTES,
    MAX_INPUT_IMAGE_BYTES,
    HarnessInput,
    ImageBlock,
    InputBlock,
    TextBlock,
)
from meiva_meta_harness.harness.session.transcript.record_file import MAX_BLOCK_BYTES

from .host_commands import SkillLoader
from .host_commands import expand_external_slash_input as _expand_slash
from .input_context import compose_external_context


class ExternalInputComposer:
    def __init__(
        self,
        writes: HostLocalWrites,
        clock: Clock,
        timestamps: TimestampSource | None,
        load_skills: SkillLoader | None,
    ) -> None:
        self._writes = writes
        self._clock = clock
        self._timestamps = timestamps
        self._load_skills = load_skills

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
        fact: HostInboundFact,
        policy: TimestampPolicy,
    ) -> tuple[list[InputBlock], str, str]:
        raw_content = await _expand_slash(
            inbound_content(fact),
            "chat" if fact.kind in CHAT_INBOUND_KINDS else fact.kind,
            config,
            self._load_skills,
        )
        files = inbound_attachments(fact.payload_json)
        if fact.kind not in CHAT_INBOUND_KINDS or (not raw_content.strip() and not files):
            raise ValueError("Host harness accepts text chat input")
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
        blocks: list[InputBlock] = []
        if content.strip():
            blocks.append(TextBlock(content))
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
    def _typed_blocks(blocks: list[InputBlock], lead: str) -> tuple[InputBlock, ...]:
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
        if lead and (not blocks or not isinstance(blocks[0], TextBlock)):
            typed.insert(0, TextBlock(lead))
        return tuple(typed)

    async def prepare(
        self,
        request: HarnessTurn,
        config: HostHarnessConfig,
        handoff: str | None = None,
        *,
        fresh_session: bool = False,
        history: tuple[str, ...] = (),
        prompted: set[str] | None = None,
    ) -> HarnessInput:
        blocks: list[InputBlock] = []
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
        fact: HostInboundFact,
        content: str,
        policy: TimestampPolicy,
        source: str,
        attachment: str | None,
    ) -> str:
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

    async def _inline_images(
        self,
        request: HarnessTurn,
        fact: HostInboundFact,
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
        fact: HostInboundFact,
        files: tuple[AttachmentInfo, ...],
        harness: Harness,
    ) -> tuple[ImageBlock, ...]:
        remaining = min(MAX_INPUT_IMAGE_BYTES, MAX_BLOCK_BYTES * 3 // 8)
        if harness is Harness.ANTIGRAVITY:
            remaining = min(remaining, MAX_SCAN_BYTES // 2)
        with self._writes.local_turn_transaction(request.agent, write=False) as (conn, state):
            if not state.writable:
                raise ValueError("The attachment claim changed before delivery")
            current = read_inbound_fact(conn, request.agent, fact.receipt.inbox_id)
            if current is None or current != fact:
                raise ValueError("The inbox input changed before delivery")
            blocks: list[ImageBlock] = []
            for file in files:
                if file.size > remaining:
                    continue
                data = read_claimed_attachment(conn, file)
                if verified_image_dimensions(data, expected_mime=file.content_type) is not None:
                    blocks.append(ImageBlock(file.content_type, base64.b64encode(data).decode()))
                    remaining -= file.size
        return tuple(blocks)

    def with_quota_warnings(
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


def _turn_notes(
    *,
    policy: TimestampPolicy,
    now: datetime,
    notes: list[str],
    opening: tuple[OpeningNote, ...],
    handoff_context: str | None,
    steps_context: str | None,
) -> str:
    if handoff_context is not None:
        notes.append(note(handoff_context, NoteTag.HARNESS_SWITCH, now=now, inputs=policy).text)
    if steps_context is not None:
        notes.append(note(steps_context, NoteTag.CONTEXT, now=now, inputs=policy).text)
    return "\n\n".join((*(item.text for item in opening), *notes))
