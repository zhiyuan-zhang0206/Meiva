# meiva:note
# meiva_harness/agent/graph/claim/_chat_inbound.py:build_chat_inbound — text vs multimodal delivery.
#
# Pure unit over the message builder (no DB / no graph run). Verifies a plain
# chat inbound still becomes an envelope-wrapped string HumanMessage, a delivered
# image upload is inlined from its workspace copy as a provider base64 block, and a
# historical `image_url` reference or a missing image degrades to a text note
# instead of crashing.
# The text is delivered as it is: nothing scans or marks it.

from __future__ import annotations

import base64
from datetime import UTC, datetime
from pathlib import Path

from langchain_core.messages import HumanMessage

from base.agents.messages.inbound import ClaimedInbound
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.clock.tests.fakes import system_clock
from base.host.boundary.fields import str_field
from base.host.boundary.json_values import is_object_dict
from base.host.env.tests.configuration import setting_bool
from base.packages.composer_commands import CommandCatalog
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.input_composer.chat_inbound import build_chat_inbound
from meiva_harness.messages.kwargs import read_meiva_kwargs

_PICKED_UP_AT = datetime(2026, 1, 1, tzinfo=UTC)


_ENVELOPE_INPUTS = TimestampPolicy.from_clock(
    system_clock(), timestamps_enabled=setting_bool("message_timestamps")
)


def _blocks(msg: HumanMessage) -> list[dict[str, object]]:
    """The message's content as a list of blocks (langchain types it broadly as
    str | list[str | dict]; a multimodal inbound is always the dict-list case)."""
    assert isinstance(msg.content, list)
    blocks = [block for block in msg.content if is_object_dict(block)]
    assert len(blocks) == len(msg.content)
    return blocks


def _inbound(content: str, payload: dict[str, object] | None = None) -> ClaimedInbound:
    return ClaimedInbound(
        id=1,
        agent_id=agent_uuid(7),
        content=content,
        kind="chat",
        source="user",
        payload=payload,
        created_at=datetime(2026, 6, 30, 12, 0, 0, tzinfo=UTC),
    )


def test_a_delivered_image_is_inlined_from_its_workspace_copy(tmp_path: Path) -> None:
    raw = b"\x89PNG\r\n\x1a\n" + b"pixels"
    shot = tmp_path / "shot.png"
    shot.write_bytes(raw)
    gone = tmp_path / "gone.png"
    batch_id = "b" * 32
    uploads: list[object] = [
        {
            "name": name,
            "size": len(raw),
            "content_type": "image/png",
            "path": str(path),
            "batch_id": batch_id,
            "ordinal": ordinal,
        }
        for ordinal, (name, path) in enumerate((("shot.png", shot), ("gone.png", gone)))
    ]
    msg = build_chat_inbound(
        _inbound("what is this?", {"image_uploads": uploads}),
        envelope_inputs=_ENVELOPE_INPUTS,
        expand_command=CommandCatalog.system(
            skills=list, home=meiva_home(), read_field=lambda _domain, _field: True
        ).expand,
        picked_up_at=_PICKED_UP_AT,
    )
    text_block, image_block, missing = _blocks(msg)
    assert missing == {"type": "text", "text": "[image gone.png unavailable]"}
    assert "what is this?" in str_field(text_block, "text")
    image_url = image_block["image_url"]
    assert is_object_dict(image_url)
    data_uri = str_field(image_url, "url")
    assert base64.standard_b64decode(data_uri.removeprefix("data:image/png;base64,")) == raw
    assert msg.additional_kwargs["meiva_image_urls"] == [
        f"/api/agents/{agent_uuid(7)}/uploads/{batch_id}/0",
        f"/api/agents/{agent_uuid(7)}/uploads/{batch_id}/1",
    ]


def test_command_chain_expands_inside_the_one_message() -> None:
    """Several commands in one inbound expand into that same message, in the
    order typed — the whole composite instruction reaches the model at once
    instead of arriving as unrelated turns."""
    msg = build_chat_inbound(
        _inbound("/recap the week /compact after the recap"),
        envelope_inputs=_ENVELOPE_INPUTS,
        expand_command=CommandCatalog.system(
            skills=list, home=meiva_home(), read_field=lambda _domain, _field: True
        ).expand,
        picked_up_at=_PICKED_UP_AT,
    )
    assert isinstance(msg.content, str)
    assert msg.content.index("Command /recap:") < msg.content.index("Command /compact:")
    assert "Additional message: the week" in msg.content
    assert "Additional message: after the recap" in msg.content


# meiva:note
# `meiva_created_at` stays the row's arrival time; `meiva_picked_up_at` is the instant the claim
# hands in as the moment the message enters the context.
def test_inbound_metadata_keeps_arrival_and_adds_pickup_time() -> None:
    arrival = _inbound("x").created_at
    assert arrival is not None
    msg = build_chat_inbound(
        _inbound("hello"),
        envelope_inputs=_ENVELOPE_INPUTS,
        expand_command=CommandCatalog.system(
            skills=list, home=meiva_home(), read_field=lambda _domain, _field: True
        ).expand,
        picked_up_at=_PICKED_UP_AT,
    )
    kw = msg.additional_kwargs
    assert kw["meiva_created_at"] == arrival.isoformat()
    assert kw["meiva_picked_up_at"] == _PICKED_UP_AT.isoformat()


def test_upload_note_inbound_carries_meiva_upload_files() -> None:
    batch_id = "a" * 32
    row = ClaimedInbound(
        id=9,
        agent_id=agent_uuid(7),
        content="- shot.png (image/png, 812 B): /home/workspaces/7/uploads/20260419-142305/shot.png",
        kind="chat",
        source="system:upload",
        payload={
            "upload_files": [
                {
                    "name": "shot.png",
                    "size": 812,
                    "content_type": "image/png",
                    "path": "/home/workspaces/7/uploads/20260419-142305/shot.png",
                    "batch_id": batch_id,
                    "ordinal": 0,
                }
            ]
        },
        created_at=datetime(2026, 6, 30, 12, 0, 0, tzinfo=UTC),
    )
    msg = build_chat_inbound(
        row,
        envelope_inputs=_ENVELOPE_INPUTS,
        expand_command=CommandCatalog.system(
            skills=list, home=meiva_home(), read_field=lambda _domain, _field: True
        ).expand,
        picked_up_at=_PICKED_UP_AT,
    )
    kw = read_meiva_kwargs(msg)
    assert kw.get("meiva_upload_files") == [
        {
            "name": "shot.png",
            "size": 812,
            "content_type": "image/png",
            "url": f"/api/agents/{agent_uuid(7)}/uploads/{batch_id}/0",
        }
    ]
