from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from base.api_contracts.harness.arp.events import InputLost, InputRejected
from base.host.boundary.json_values import is_object_dict
from base.lm.harness.antigravity.transcript.input_store import (
    ROW_KEY,
    BoundInput,
    Ledger,
    SentInput,
    bind_inputs,
    drop_input,
    input_row_digest,
    inputs_path,
    inputs_path_for,
    load_ledger,
    prompt_image_count,
    prompt_media_count,
    prompt_text_sha256,
    received_keys,
    record_bound_inputs,
    record_sent_input,
    resolve_inputs,
    row_input_key,
    text_sha256,
    unbound_inputs,
    verified_context_keys,
)
from base.lm.harness.antigravity.wire.acp import (
    MAX_ACP_MEDIA_BYTES,
    PromptCapabilities,
    prompt_blocks,
)
from base.lm.harness.delivery import AudioBlock, FileBlock, ImageBlock, TextBlock, VideoBlock
from base.lm.harness.session.transcript.record_file import RecordFile


def request(text: str, footer: str = "") -> dict[str, object]:
    return {"type": "USER_INPUT", "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>{footer}"}


def sent(key: str, text: str, floor: int = 0, images: int = 0) -> SentInput:
    return SentInput(key, floor, text_sha256(text), images)


def resolved(
    rows: list[dict[str, object]], *entries: SentInput, bound: dict[int, str] | None = None
):
    return resolve_inputs(enumerate(rows), Ledger(entries, bound or {}))


def test_the_prompt_carries_no_marker_and_hashes_to_what_the_cli_records() -> None:
    blocks = prompt_blocks([TextBlock("[t] a"), ImageBlock("image/png", "YQ=="), TextBlock("b\n")])
    assert blocks == [
        {"type": "text", "text": "[t] a"},
        {"type": "image", "mimeType": "image/png", "data": "YQ=="},
        {"type": "text", "text": "b\n"},
    ]
    assert "meiva-input" not in json.dumps(blocks)
    assert prompt_text_sha256(blocks) == text_sha256("[t] ab") and prompt_image_count(blocks) == 1
    assert prompt_blocks([ImageBlock("image/png", "YQ==")])[0]["type"] == "image"


def test_prompt_blocks_strip_non_whitespace_control_chars_before_hashing() -> None:
    blocks = prompt_blocks([TextBlock("a\x00b\x07c\x08d\x0be\x0cf\x1bg\x7fh\ti\nj\rk")])
    assert blocks == [{"type": "text", "text": "abcdefgh\ti\nj\rk"}]
    assert prompt_text_sha256(blocks) == text_sha256("abcdefgh\ti\nj\rk")


@pytest.mark.parametrize(
    ("sent_text", "stored_text", "canonical"),
    [
        ("SS\u200b\u200bE", "SSE", "SSE"),
        ("\ufeff  \u4e2d\u6587\u200c\u200d\u2060  ", "\u4e2d\u6587", "\u4e2d\u6587"),
        ("a\u200eb\u202ac\u202c", "ab\u202ac", "abc"),
        ("a\x00b\x7f\tc\nd\re", "a\x1bb\tc\nd\re", "ab\tc\nd\re"),
    ],
)
def test_input_binds_when_provider_strips_invisible_characters(
    sent_text: str, stored_text: str, canonical: str
) -> None:
    blocks = [{"type": "text", "text": sent_text}]
    digest = prompt_text_sha256(blocks)
    entry = SentInput("message", 0, digest, 0)

    assert digest == text_sha256(canonical)
    assert resolved([request(canonical + "!"), request(stored_text)], entry) == {1: "message"}


@pytest.mark.parametrize("text", ["plain text", "\u4f60\u597d \U0001f319", "a\tb\nc\rd"])
def test_ordinary_input_hash_is_unchanged(text: str) -> None:
    blocks = [{"type": "text", "text": text}]
    assert prompt_text_sha256(blocks) == text_sha256(text)
    assert resolved([request(text)], sent("existing", text)) == {0: "existing"}


def test_a_row_is_bound_by_the_digest_of_its_whole_text_never_by_a_part_of_it() -> None:
    rows = [request("[2026-11-26 Thu 15:06:52]\n\nB"), request("B")]
    assert resolved(rows, sent("one", "B")) == {1: "one"}
    assert resolved(rows, sent("part", "[2026-11-26 Thu 15:06:52]")) == {}


def test_equal_texts_sent_in_a_row_take_their_rows_one_to_one_in_file_order() -> None:
    rows = [request("again"), request("again"), request("again")]
    entries = (sent("a", "again"), sent("b", "again"), sent("c", "again"))
    assert resolved(rows, *entries) == {0: "a", 1: "b", 2: "c"}


def test_a_row_written_before_the_input_was_sent_is_not_its_row() -> None:
    rows = [request("B"), request("B")]
    assert resolved(rows, sent("k", "B", floor=1)) == {1: "k"}
    assert resolved(rows[:1], sent("k", "B", floor=1)) == {}


def test_an_earlier_binding_is_kept_and_its_sent_entry_is_not_consumed_again() -> None:
    rows = [request("again"), request("again")]
    entries = (sent("a", "again"), sent("b", "again"))
    ledger = Ledger(entries, {0: "a"}, bindings=(BoundInput("a", 0, input_row_digest(rows[0])),))
    assert resolve_inputs(enumerate(rows), ledger) == {0: "a", 1: "b"}


def test_a_bound_entry_resolves_at_its_exact_offset() -> None:
    rows = [request("again"), request("again")]
    entries = (sent("a", "again"), sent("b", "again"))
    assert resolved(rows, *entries, bound={0: "a"}) == {0: "a", 1: "b"}
    assert resolved(rows, *entries, bound={1: "a"}) == {0: "b", 1: "a"}


def test_a_row_with_a_legacy_marker_is_never_taken_by_a_new_input() -> None:
    legacy = request(f"<!-- meiva-input:{'a' * 64} -->\nB")
    assert resolved([legacy], sent("k", "B")) == {}
    assert resolved([legacy], sent("k", f"<!-- meiva-input:{'a' * 64} -->\nB")) == {}


def test_an_image_only_input_is_bound_by_its_media_count() -> None:
    one: dict[str, object] = {
        **request("", "\n<ADDITIONAL_METADATA>uploaded</ADDITIONAL_METADATA>"),
        "media": [{}],
    }
    two: dict[str, object] = {**request(""), "media": [{}, {}]}
    assert resolved([one, two], sent("k", "", images=2)) == {1: "k"}


def test_text_with_images_and_a_footer_is_bound() -> None:
    row: dict[str, object] = {
        **request("look", "\n<ADDITIONAL_METADATA>time</ADDITIONAL_METADATA>"),
        "media": [{}],
    }
    assert resolved([row], sent("k", "look", images=1)) == {0: "k"}


def test_a_legacy_marker_names_a_key_only_among_the_keys_asked_about() -> None:
    legacy = request(f"<!-- meiva-input:{text_sha256('k1')} -->\nold")
    assert row_input_key(legacy, ["k1", "k2"]) == "k1"
    assert row_input_key(legacy, ["k2"]) is None
    assert received_keys([legacy, {"type": "USER_INPUT", ROW_KEY: "k2"}], ["k1", "k3"]) == {"k1"}
    assert row_input_key(request("plain"), ["k1"]) is None


def test_the_ledger_is_appended_before_a_crash_and_read_back(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "meiva-inputs.jsonl"
    record_sent_input(path, key="a", min_offset=0, text_sha256=text_sha256("x"), image_count=0)
    record_sent_input(path, key="b", min_offset=7, text_sha256=text_sha256("y"), image_count=1)
    record_bound_inputs(path, {3: "a"})
    record_bound_inputs(path, {3: "a", 9: "b"})
    ledger = load_ledger(path)
    assert [(s.key, s.min_offset, s.image_count) for s in ledger.sent] == [("a", 0, 0), ("b", 7, 1)]
    assert ledger.bound == {3: "a", 9: "b"}
    assert path.read_text().count('"kind":"bound"') == 2
    path.write_text(path.read_text() + '{"kind":"sent","ke')
    assert load_ledger(path) == ledger
    assert load_ledger(tmp_path / "absent.jsonl") == Ledger()


@pytest.mark.parametrize("kept", [18, -1])
def test_a_line_cut_off_mid_write_does_not_spoil_the_next_one(tmp_path: Path, kept: int) -> None:
    path = tmp_path / "meiva-inputs.jsonl"
    record_sent_input(path, key="a", min_offset=0, text_sha256=text_sha256("x"), image_count=0)
    whole = path.read_bytes()
    record_sent_input(path, key="cut", min_offset=0, text_sha256=text_sha256("y"), image_count=0)
    _ = path.write_bytes(whole + path.read_bytes()[len(whole) :][:kept])
    record_sent_input(path, key="c", min_offset=0, text_sha256=text_sha256("z"), image_count=0)
    record_bound_inputs(path, {3: "a"})
    ledger = load_ledger(path)
    assert [item.key for item in ledger.sent] == ["a", "c"] and ledger.bound == {3: "a"}


def test_a_ledger_line_of_an_unknown_shape_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "meiva-inputs.jsonl"
    path.write_text('{"kind":"other"}\n')
    with pytest.raises(ValueError, match="unexpected shape"):
        _ = load_ledger(path)


def test_a_dropped_input_gives_up_its_place_so_a_later_equal_input_takes_the_row() -> None:
    rows = [request("again")]
    ledger = Ledger((sent("old", "again"), sent("new", "again")), {}, ("old",))
    assert resolve_inputs(enumerate(rows), ledger) == {0: "new"}
    images = Ledger((sent("old", "", images=1), sent("new", "", images=1)), {}, ("old",))
    row: dict[str, object] = {**request(""), "media": [{}]}
    assert resolve_inputs([(5, row)], images) == {5: "new"}


def test_dropping_is_recorded_once_and_only_for_an_input_still_unbound(tmp_path: Path) -> None:
    path = inputs_path_for(tmp_path, "conv")
    record_sent_input(path, key="a", min_offset=0, text_sha256=text_sha256("x"), image_count=0)
    record_sent_input(path, key="b", min_offset=0, text_sha256=text_sha256("y"), image_count=0)
    record_bound_inputs(path, {4: "b"})
    for event in (InputRejected("a", "why", 1), InputLost("a", 1), InputLost("b", 1)):
        drop_input(tmp_path, "conv", event)
    drop_input(tmp_path, "conv", InputLost("never-sent", 1))
    drop_input(tmp_path, None, InputLost("a", 1))
    drop_input(tmp_path, "conv", object())
    assert load_ledger(path).dropped == ("a",)
    assert unbound_inputs(load_ledger(path)) == []


def test_concurrent_writers_record_one_binding(tmp_path: Path) -> None:
    path = tmp_path / "meiva-inputs.jsonl"
    record_sent_input(path, key="a", min_offset=0, text_sha256=text_sha256("x"), image_count=0)
    with ThreadPoolExecutor(8) as pool:
        for future in [pool.submit(record_bound_inputs, path, {3: "a"}) for _ in range(16)]:
            future.result()
    assert path.read_text().count('"kind":"bound"') == 1


def test_projection_binding_retains_explicit_legacy_delivery_proof(
    tmp_path: Path,
) -> None:
    record = tmp_path / "transcript_full.jsonl"
    raw_rows: list[dict[str, object]] = [
        {**request("spoofed"), ROW_KEY: "spoof"},
        request("steered"),
        request(f"<!-- meiva-input:{text_sha256('legacy')} -->\nold"),
        {"type": "PLANNER_RESPONSE", "content": "answer", ROW_KEY: "spoof"},
    ]
    _ = record.write_text("".join(json.dumps(row) + "\n" for row in raw_rows))
    record_sent_input(
        inputs_path(record),
        key="steer-1",
        min_offset=0,
        text_sha256=text_sha256("steered"),
        image_count=0,
    )

    file_rows = RecordFile(record).rows_after(0).rows
    bound_rows, fresh = bind_inputs(record, file_rows)
    assert ROW_KEY not in bound_rows[0]
    assert bound_rows[1].get(ROW_KEY) == "steer-1"
    assert ROW_KEY not in bound_rows[3]

    assert fresh is not None
    record_bound_inputs(*fresh)
    bindings = load_ledger(inputs_path(record)).bound_entries()
    assert bindings == (
        BoundInput("steer-1", file_rows[1].offset, input_row_digest(file_rows[1].row)),
    )


def test_verified_context_keys_requires_done_user_input_and_llm_entry_evidence() -> None:
    u_pending: dict[str, object] = {**request("p"), "status": "PENDING", ROW_KEY: "k-pending"}
    u_done_alone: dict[str, object] = {**request("a"), "status": "DONE", ROW_KEY: "k-alone"}
    u_done_output: dict[str, object] = {**request("b"), "status": "DONE", ROW_KEY: "k-output"}
    assert (
        verified_context_keys(
            [u_pending, u_done_alone, u_done_output], ["k-pending", "k-alone", "k-output"]
        )
        == ()
    )
    assert verified_context_keys(
        [u_pending, u_done_alone, u_done_output],
        ["k-pending", "k-alone", "k-output"],
        model_output_keys=("k-pending", "k-output"),
    ) == ("k-output",)
    # A subsequent PLANNER_RESPONSE in GENERATING/RUNNING/DONE releases prior DONE inputs only.
    for status in ("GENERATING", "RUNNING", "DONE"):
        rows: list[dict[str, object]] = [
            u_pending,
            u_done_alone,
            {"type": "PLANNER_RESPONSE", "status": status},
            u_done_output,
        ]
        assert verified_context_keys(rows, ["k-pending", "k-alone", "k-output"]) == ("k-alone",)


def test_multimodal_prompt_blocks_encode_image_audio_video_and_pdf() -> None:
    audio = AudioBlock("audio/wav", "YQ==")
    video = VideoBlock("video/mp4", "Yg==", uri="file:///ws/clip.mp4")
    pdf = FileBlock("application/pdf", "Yw==")
    full = PromptCapabilities.from_initialize(
        {
            "agentCapabilities": {
                "promptCapabilities": {"image": True, "audio": True, "embeddedContext": True}
            }
        }
    )
    encoded = prompt_blocks(
        [TextBlock("hi"), ImageBlock("image/png", "ZA=="), audio, video, pdf],
        capabilities=full,
    )
    assert encoded[:4] == [
        {"type": "text", "text": "hi"},
        {"type": "image", "mimeType": "image/png", "data": "ZA=="},
        {"type": "audio", "mimeType": "audio/wav", "data": "YQ=="},
        {
            "type": "resource",
            "resource": {"uri": "file:///ws/clip.mp4", "mimeType": "video/mp4", "blob": "Yg=="},
        },
    ]
    resource = encoded[4].get("resource")
    assert encoded[4]["type"] == "resource" and is_object_dict(resource)
    pdf_uri = resource["uri"]
    assert resource["mimeType"] == "application/pdf" and resource["blob"] == "Yw=="
    assert isinstance(pdf_uri, str) and pdf_uri.startswith("urn:meiva:media:")
    assert prompt_image_count(encoded) == 1 and prompt_media_count(encoded) == 4
    assert prompt_text_sha256(encoded) == text_sha256("hi")

    embedded_only = PromptCapabilities(image=True, audio=False, embedded_context=True)
    audio_resource = prompt_blocks([audio], capabilities=embedded_only)[0].get("resource")
    assert is_object_dict(audio_resource) and audio_resource["mimeType"] == "audio/wav"


def test_multimodal_negotiation_handles_caps_and_size_limits() -> None:
    import base64

    full = PromptCapabilities(image=True, audio=True, embedded_context=True)
    oversized = base64.b64encode(b"x" * (MAX_ACP_MEDIA_BYTES + 1)).decode()
    fallback = full.negotiate([VideoBlock("video/mp4", oversized, uri="file:///ws/huge.mp4")])
    assert len(fallback) == 1 and isinstance(fallback[0], TextBlock)
    assert "Oversized video" in fallback[0].text and "file:///ws/huge.mp4" in fallback[0].text
    with pytest.raises(ValueError, match="exceeds"):
        _ = full.negotiate([VideoBlock("video/mp4", oversized)])
    with pytest.raises(ValueError, match="exceeds"):
        _ = full.negotiate([ImageBlock("image/png", oversized)])

    legacy_caps = PromptCapabilities.from_initialize({"agentCapabilities": {}})
    assert legacy_caps == PromptCapabilities(image=True, audio=False, embedded_context=False)
    unsupported = legacy_caps.negotiate(
        [VideoBlock("video/mp4", "Yg==", uri="file:///ws/clip.mp4")]
    )
    assert len(unsupported) == 1 and isinstance(unsupported[0], TextBlock)
    assert "Unsupported video" in unsupported[0].text
    with pytest.raises(ValueError, match="audio-only prompt"):
        _ = legacy_caps.negotiate([AudioBlock("audio/wav", "YQ==")])
    with pytest.raises(ValueError, match="image-only prompt"):
        _ = PromptCapabilities(image=False).negotiate([ImageBlock("image/png", "YQ==")])


def test_media_only_input_binds_by_media_count_and_keeps_legacy_image_count_rows(
    tmp_path: Path,
) -> None:
    one: dict[str, object] = {**request(""), "media": [{"mime_type": "audio/wav"}]}
    two: dict[str, object] = {
        **request(""),
        "media": [{"mime_type": "video/mp4"}, {"mime_type": "application/pdf"}],
    }
    sent_two = SentInput("vid-pdf", 0, text_sha256(""), image_count=0, media_count=2)
    assert resolved([one, two], sent_two) == {1: "vid-pdf"}

    path = tmp_path / "meiva-inputs.jsonl"
    legacy_line = {
        "kind": "sent",
        "key": "legacy-img",
        "min_offset": 0,
        "text_sha256": text_sha256(""),
        "image_count": 1,
    }
    _ = path.write_text(json.dumps(legacy_line) + "\n")
    record_sent_input(
        path,
        key="new-media",
        min_offset=10,
        text_sha256=text_sha256(""),
        image_count=0,
        media_count=2,
    )
    loaded = load_ledger(path)
    assert loaded.sent[0].media_count is None
    assert loaded.sent[0].expected_media_count == 1
    assert loaded.sent[1].media_count == 2
    assert loaded.sent[1].expected_media_count == 2

    bad_path = tmp_path / "bad.jsonl"
    bad_line = {**legacy_line, "image_count": 2, "media_count": 1}
    _ = bad_path.write_text(json.dumps(bad_line) + "\n")
    with pytest.raises(ValueError, match="unexpected shape"):
        _ = load_ledger(bad_path)
