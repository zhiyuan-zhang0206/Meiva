from __future__ import annotations

import asyncio
import base64
from collections.abc import Sequence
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
    IMAGE_MIME_TYPES,
    MAX_IMAGE_BYTES,
    MAX_INPUT_IMAGE_BYTES,
    HarnessInput,
    ImageBlock,
    InputBlock,
    TextBlock,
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
    inbound_attachments,
    read_claimed_attachment,
)

from .host_commands import SkillLoader
from .host_commands import expand_external_slash_input as _expand_slash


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
        if fact.kind is InboxKind.RETIRED or (not raw_content.strip() and not files):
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
        if fact.kind is InboxKind.HARNESS_HANDOFF:
            content = ""
        images = await self._inline_images(request, fact, config.harness, files)
        blocks: list[InputBlock] = []
        if content.strip():
            blocks.append(TextBlock(content))
        blocks.extend(images)
        return blocks

    async def members(self, request: HarnessTurn, config: HostHarnessConfig) -> list[InputBlock]:
        """The messages of the input, each with the images that belong to it."""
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
        return await asyncio.to_thread(self._claimed_images, request, fact, eligible, harness)

    def _claimed_images(
        self,
        request: HarnessTurn,
        fact: HostInboundFact,
        files: tuple[AttachmentInfo, ...],
        harness: Harness,
    ) -> tuple[ImageBlock, ...]:
        remaining = min(MAX_INPUT_IMAGE_BYTES, MAX_BLOCK_BYTES * 3 // 8)
        if harness is Harness.ANTIGRAVITY:
            remaining = min(remaining, MAX_SCAN_BYTES // 2)
        blocks: list[ImageBlock] = []
        for file in files:
            if file.size > remaining:
                continue
            data = self._read_claimed(request, fact, file)
            # Outside the transaction, which holds up every other database read of the Host: the
            # first check in a process loads the image library, and that has taken seconds.
            if self._image_dimensions(data, expected_mime=file.content_type) is not None:
                blocks.append(ImageBlock(file.content_type, base64.b64encode(data).decode()))
                remaining -= file.size
        return tuple(blocks)

    def _read_claimed(
        self, request: HarnessTurn, fact: HostInboundFact, file: AttachmentInfo
    ) -> bytes:
        with self._writes.local_turn_transaction(request.agent, write=False) as (conn, state):
            if not state.writable:
                raise ValueError("The attachment claim changed before delivery")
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
