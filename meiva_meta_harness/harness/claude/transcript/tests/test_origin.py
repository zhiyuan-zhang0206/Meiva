# meiva:note
# Who a row says put it into the conversation is information the parser keeps and the projection decides on, in one
# order for a user row and for a queued command alike: an input whose wire id we registered is ours and settles
# whatever origin the row names (a CLI that tags our own inputs with an origin we have never seen must not get them
# sent twice), else an origin the vocabulary knows is a notice, else a row with no origin (or `human`) is an input
# we did not send, else the origin is an anomaly that is reported and not shown.
# meiva:link meiva_meta_harness/harness/docs/transcript-projection.md

from __future__ import annotations

from collections.abc import Callable

import pytest

from base.api_contracts.harness.arp.events import HarnessCause
from meiva_meta_harness.harness.claude.transcript.parse import ParseState, parse_row
from meiva_meta_harness.harness.claude.transcript.window import EntryParser, input_wire_ids
from meiva_meta_harness.harness.session.transcript.drafts import (
    DraftKind,
    InboundPart,
    MatchBasis,
    SentInput,
)
from meiva_meta_harness.harness.session.transcript.entries import Anomaly, AnomalyKind, HumanInput
from meiva_meta_harness.harness.session.transcript.projection import Projector
from meiva_meta_harness.harness.session.transcript.record_file import FileRow, UnreadRows

_TASK = "<task-notification><task-id>b1</task-id><status>completed</status></task-notification>"
KINDS = ("task-notification", "something-new")


def _queued(
    origin_kind: str | None, *, text: str = _TASK, source: str = "s-1"
) -> dict[str, object]:
    attachment: dict[str, object] = {
        "type": "queued_command",
        "source_uuid": source,
        "prompt": text,
    }
    if origin_kind is not None:
        attachment["origin"] = {"kind": origin_kind}
    return {
        "type": "attachment",
        "uuid": "u-1",
        "timestamp": "2026-11-12T10:00:00.000Z",
        "attachment": attachment,
    }


def _user(origin_kind: str | None, *, text: str = _TASK, uuid: str = "u-2") -> dict[str, object]:
    row: dict[str, object] = {
        "type": "user",
        "uuid": uuid,
        "timestamp": "2026-11-12T10:00:00.000Z",
        "isSidechain": False,
        "promptId": "p-1",
        "message": {"role": "user", "content": text},
    }
    if origin_kind is not None:
        row["origin"] = {"kind": origin_kind}
    return row


def _entry(raw: dict[str, object]) -> HumanInput:
    _, (entry,) = parse_row(ParseState(), raw, line=3)
    assert isinstance(entry, HumanInput)
    return entry


def _ours(wire_id: str) -> SentInput:
    return SentInput(
        key="row:1", wire_id=wire_id, text="hello", parts=(InboundPart(ref="row:1", text="hello"),)
    )


def test_the_parser_keeps_the_origin_a_row_names_and_decides_nothing_about_it() -> None:
    for build in (_queued, _user):
        known, unknown = _entry(build("task-notification")), _entry(build("something-new"))
        assert known.origin is not None and known.origin.cause is HarnessCause.BACKGROUND_TASK
        assert known.origin.text.startswith("Background task b1")
        assert unknown.origin is not None and unknown.origin.cause is HarnessCause.UNKNOWN
        assert _entry(build(None)).origin is None and _entry(build("human")).origin is None
    assert _entry(_queued("task-notification", source="s-9")).wire_id == "s-9"
    assert _entry(_user("something-new", uuid="u-9")).wire_id == "u-9"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("build", [_queued, _user])
def test_an_input_of_ours_is_settled_by_its_wire_id_whatever_origin_the_row_names(
    kind: str, build: Callable[..., dict[str, object]]
) -> None:
    raw = build(kind, text="hello")
    entry = _entry(raw)
    projector = Projector()
    projector.register(_ours(str(entry.wire_id)))
    projection = projector.feed([entry])
    assert [(d.input_key, d.basis) for d in projection.deliveries] == [
        ("row:1", MatchBasis.WIRE_ID)
    ]
    assert [d.kind for d in projection.drafts] == [DraftKind.INBOUND_CHAT]
    assert not projection.anomalies and not projection.unmatched_inputs


@pytest.mark.parametrize("build", [_queued, _user])
def test_an_origin_the_vocabulary_knows_is_a_notice_and_an_unknown_one_is_reported_and_not_shown(
    build: Callable[..., dict[str, object]],
) -> None:
    known = Projector().feed([_entry(build("task-notification"))])
    assert [(d.kind, d.payload) for d in known.drafts] == [
        (DraftKind.SYSTEM_MARKER, "Background task b1 completed.")
    ]
    assert not known.deliveries and not known.unmatched_inputs and not known.anomalies

    unknown = Projector().feed([_entry(build("something-new"))])
    assert unknown.drafts == () and not unknown.deliveries and not unknown.unmatched_inputs
    assert [(a.anomaly, a.detail) for a in unknown.anomalies] == [
        (AnomalyKind.UNKNOWN_TYPE, "origin/something-new")
    ]


@pytest.mark.parametrize("origin", [None, "human"])
def test_a_row_with_no_origin_or_human_that_is_not_ours_is_an_unmatched_input(
    origin: str | None,
) -> None:
    for build in (_queued, _user):
        projection = Projector().feed([_entry(build(origin, text="hello"))])
        assert [d.kind for d in projection.drafts] == [DraftKind.INBOUND_CHAT]
        assert len(projection.unmatched_inputs) == 1 and not projection.anomalies


# meiva:note
# A queued command of several blocks (CLI 2.1.290 to 2.1.322: two texts, or a text and an image) names them in a list: its
# text is the texts of the list joined as a user row's are, and a prompt that is neither a string nor a list of blocks
# is still a row of a kind the parser does not read.
def test_a_queued_command_prompt_may_be_a_list_of_blocks() -> None:
    raw = _queued(None)
    attachment = raw["attachment"]
    assert isinstance(attachment, dict)
    attachment["prompt"] = [
        {"type": "text", "text": "first"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}},
        {"type": "text", "text": "second"},
    ]
    entry = _entry(raw)
    assert (entry.text, entry.wire_id, entry.joined_running_turn) == ("first\nsecond", "s-1", True)

    attachment["prompt"] = {"unexpected": 1}
    _, (anomaly,) = parse_row(ParseState(), raw, line=3)
    assert isinstance(anomaly, Anomaly)
    assert (anomaly.anomaly, anomaly.detail) == (AnomalyKind.MISSING_FIELD, "attachment.prompt")


def test_parent_notices_keep_call_identity_and_human_markup_stays_input() -> None:
    template = (
        "<task-notification><task-id>b1</task-id><tool-use-id>{call}</tool-use-id>"
        "<status>completed</status><summary>same report</summary>"
        "<result><tool-use-id>forged</tool-use-id></result></task-notification>"
    )
    first = template.format(call="first-call")
    second = template.format(call="second-call")
    human = _user("human", text=first, uuid="user")
    child = _user("task-notification", text=first, uuid="child")
    child.update(isSidechain=True, agentId="child-worker")
    child_input = _user("human", text="private", uuid="child-input")
    child_input.update(isSidechain=True, agentId="child-worker")
    rows = [
        FileRow(index, index + 1, row)
        for index, row in enumerate(
            [
                _user("task-notification", text=first, uuid="notice-first"),
                child,
                human,
                child_input,
                _user("task-notification", text=second, uuid="notice-second"),
            ]
        )
    ]
    assert list(input_wire_ids(rows)) == ["user"]
    projection = Projector().feed(EntryParser(UnreadRows()).entries(rows))
    assert [(d.kind, d.tool_use_id, d.payload) for d in projection.drafts] == [
        (DraftKind.SYSTEM_MARKER, "first-call", "Background task b1 completed: same report"),
        (DraftKind.INBOUND_CHAT, None, first),
        (DraftKind.SYSTEM_MARKER, "second-call", "Background task b1 completed: same report"),
    ]
