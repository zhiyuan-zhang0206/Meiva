from __future__ import annotations

import asyncio
import base64
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from base.agents.messages.timestamp_policy import TimestampPolicy, TimestampSource
from base.agents.prompt.compose import inbox_text
from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.quote import host_chat_quote, quoted_context
from base.api_contracts.harness.values import AttachmentInfo
from base.clock import Clock
from base.host.boundary.image_probe import verified_image_dimensions
from base.lm.harness.antigravity.transcript.input_store import MAX_SCAN_BYTES
from base.lm.harness.delivery import (
    AUDIO_MIME_TYPES,
    FILE_MIME_TYPES,
    IMAGE_MIME_TYPES,
    MAX_IMAGE_BYTES,
    MAX_INPUT_IMAGE_BYTES,
    VIDEO_MIME_TYPES,
    AudioBlock,
    FileBlock,
    HarnessInput,
    ImageBlock,
    InputBlock,
    TextBlock,
    VideoBlock,
)
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
    inbound_content,
    inbound_peer_for,
    inbound_received_at,
    inbound_source,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    attachment_notice,
    attachment_path,
    inbound_attachments,
    read_claimed_attachment,
)

from .host_commands import SkillLoader
from .host_commands import expand_external_slash_input as _expand_slash

_ANTIGRAVITY_MEDIA_MIME_TYPES = (
    IMAGE_MIME_TYPES | AUDIO_MIME_TYPES | VIDEO_MIME_TYPES | FILE_MIME_TYPES
)


class ImageDimensions(Protocol):
    def __call__(self, data: bytes, *, expected_mime: str | None) -> tuple[int, int] | None: ...


class ExternalInputComposer:
    def __init__(
        self,
        writes: HostLocalWrites,
        clock: Clock,
        timestamps: TimestampSource | None,
        load_skills: SkillLoader | None,
        image_dimensions: ImageDimensions = verified_image_dimensions,
    ) -> None:
        self._writes = writes
        self._clock = clock
        self._timestamps = timestamps
        self._load_skills = load_skills
        self._image_dimensions = image_dimensions

    async def _member_prompt(
        self,
        request: HarnessTurn,
        config: HostHarnessConfig,
        fact: HostInboundFact,
        policy: TimestampPolicy,
    ) -> list[InputBlock]:
        raw_content = await _expand_slash(
            inbound_content(fact),
            fact.kind,
            config,
            self._load_skills,
        )
        files = inbound_attachments(fact.payload_json)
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
        if fact.kind is InboxKind.HARNESS_HANDOFF:
            content = ""
        attachments, skipped_notes = await self._inline_attachments(request, fact, config, files)
        if skipped_notes:
            note_text = "\n".join(skipped_notes)
            content = f"{content}\n\n{note_text}" if content.strip() else note_text
        blocks: list[InputBlock] = []
        if content.strip():
            blocks.append(TextBlock(content))
        blocks.extend(attachments)
        return blocks

    async def members(self, request: HarnessTurn, config: HostHarnessConfig) -> list[InputBlock]:
        """The messages of the input, each with the inline media that belong to it."""
        policy = TimestampPolicy.off() if self._timestamps is None else self._timestamps.policy()
        blocks: list[InputBlock] = []
        for fact in request.members:
            blocks.extend(await self._member_prompt(request, config, fact, policy))
        return blocks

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

    async def _inline_attachments(
        self,
        request: HarnessTurn,
        fact: HostInboundFact,
        config: HostHarnessConfig,
        files: list[AttachmentInfo],
    ) -> tuple[tuple[InputBlock, ...], list[str]]:
        if config.harness is not Harness.ANTIGRAVITY:
            eligible = tuple(
                file
                for file in files
                if file.content_type in IMAGE_MIME_TYPES and file.size <= MAX_IMAGE_BYTES
            )
            if not eligible:
                return (), []
            blocks = await asyncio.to_thread(
                self._claimed_attachments, request, fact, eligible, config.harness, config.workspace
            )
            return blocks, []
        candidate = tuple(
            file for file in files if file.content_type in _ANTIGRAVITY_MEDIA_MIME_TYPES
        )
        if not candidate:
            return (), []
        return await asyncio.to_thread(
            self._claimed_antigravity_attachments,
            request,
            fact,
            candidate,
            config.workspace,
        )

    def _inline_budget(self, harness: Harness) -> int:
        budget = min(MAX_INPUT_IMAGE_BYTES, MAX_BLOCK_BYTES * 3 // 8)
        if harness is Harness.ANTIGRAVITY:
            return min(budget, MAX_SCAN_BYTES // 2)
        return budget

    def _media_block(
        self, file: AttachmentInfo, data: bytes, *, workspace: Path
    ) -> InputBlock | None:
        if file.content_type in IMAGE_MIME_TYPES:
            # Outside the transaction, which holds up every other database read of the Host: the
            # first check in a process loads the image library, and that has taken seconds.
            if self._image_dimensions(data, expected_mime=file.content_type) is None:
                return None
            return ImageBlock(file.content_type, base64.b64encode(data).decode())
        encoded = base64.b64encode(data).decode()
        uri = (workspace / attachment_path(file)).as_uri()
        if file.content_type in AUDIO_MIME_TYPES:
            return AudioBlock(file.content_type, encoded, uri=uri)
        if file.content_type in VIDEO_MIME_TYPES:
            return VideoBlock(file.content_type, encoded, uri=uri)
        return FileBlock(file.content_type, encoded, uri=uri)

    def _claimed_attachments(
        self,
        request: HarnessTurn,
        fact: HostInboundFact,
        files: tuple[AttachmentInfo, ...],
        harness: Harness,
        workspace: Path,
    ) -> tuple[InputBlock, ...]:
        remaining = self._inline_budget(harness)
        blocks: list[InputBlock] = []
        for file in files:
            if file.size > remaining:
                continue
            data = self._read_claimed(request, fact, file)
            block = self._media_block(file, data, workspace=workspace)
            if block is not None:
                blocks.append(block)
                remaining -= file.size
        return tuple(blocks)

    def _claimed_antigravity_attachments(
        self,
        request: HarnessTurn,
        fact: HostInboundFact,
        files: tuple[AttachmentInfo, ...],
        workspace: Path,
    ) -> tuple[tuple[InputBlock, ...], list[str]]:
        remaining = self._inline_budget(Harness.ANTIGRAVITY)
        blocks: list[InputBlock] = []
        skipped: list[str] = []
        for file in files:
            if file.size > MAX_IMAGE_BYTES or file.size > remaining:
                skipped.append(
                    f"Not inlined (exceeds inline media limit): {attachment_path(file)} "
                    f"({file.content_type}, {file.size} bytes). Read it from the workspace path above."
                )
                continue
            data = self._read_claimed(request, fact, file)
            block = self._media_block(file, data, workspace=workspace)
            if block is not None:
                blocks.append(block)
                remaining -= file.size
        return tuple(blocks), skipped

    def _read_claimed(
        self, request: HarnessTurn, fact: HostInboundFact, file: AttachmentInfo
    ) -> bytes:
        with self._writes.local_turn_transaction(request.agent, write=False) as (conn, _):
            current = read_inbound_fact(conn, request.agent, fact.receipt.inbox_id)
            if current is None or current != fact:
                raise ValueError("The inbox input changed before delivery")
            return read_claimed_attachment(conn, file)


def led_input(key: str, lead: str, blocks: Sequence[InputBlock]) -> HarnessInput:
    """One input whose text opens with `lead`."""
    if not lead:
        return HarnessInput(key, tuple(blocks))
    first = blocks[0] if blocks else None
    if isinstance(first, TextBlock):
        return HarnessInput(key, (TextBlock(f"{lead}\n\n{first.text}"), *blocks[1:]))
    return HarnessInput(key, (TextBlock(lead), *blocks))
