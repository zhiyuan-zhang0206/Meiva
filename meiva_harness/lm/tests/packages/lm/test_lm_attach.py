from __future__ import annotations

import base64
from pathlib import Path

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from PIL import Image

from base.lm.attach.constants import (
    ATTACH_MAX_FILE_BYTES,
    ATTACH_MAX_FILES_PER_TURN,
    ATTACH_MAX_TOTAL_BYTES,
    ATTACH_MEDIA_MIME,
    media_type_for_mime,
)
from meiva_harness.lm.attach.files import pack_attachments
from meiva_harness.lm.attach.packing import (
    AttachEntry,
    AttachmentPack,
    DimensionsObserved,
    DimensionsRequest,
    Observation,
    PackRequest,
    ReadObserved,
    ReadRequest,
    StatObserved,
    StatRequest,
    file_size_error,
    plan_attachments,
)
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import media_types_for_model
from meiva_harness.lm.provider_api import AttachPolicy, ProviderBinding
from meiva_harness.lm.tests.packages.model_catalog import AddBindings


def _entry(path: Path, label: str | None = None) -> AttachEntry:
    return AttachEntry(path=str(path.resolve()), label=label)


def _png(path: Path, size: tuple[int, int] = (2, 2)) -> bytes:
    Image.new("RGB", size, "white").save(path)
    return path.read_bytes()


def _padded_png(path: Path, file_size: int, *, dimensions: tuple[int, int] = (2, 2)) -> None:
    image_bytes = _png(path, dimensions)
    assert len(image_bytes) <= file_size
    path.write_bytes(image_bytes + b"\0" * (file_size - len(image_bytes)))


def test_deepseek_image_uses_a_data_uri_block(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    model_name = "deepseek-flash"
    image_path = tmp_path / "example.png"
    image_bytes = _png(image_path)

    pack = pack_attachments(model_name, [_entry(image_path)], catalog=model_catalog)

    assert pack is not None
    assert pack.delivered == [str(image_path.resolve())]
    assert pack.blocks[2] == {
        "type": "image_url",
        "image_url": {"url": f"data:image/png;base64,{base64.b64encode(image_bytes).decode()}"},
    }


def test_blocks_interleave_each_caption_line_with_its_media(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    image_path = tmp_path / "example.png"
    image_bytes = _png(image_path)
    unknown = tmp_path / "notes.txt"
    unknown.write_text("not media")

    pack = pack_attachments(
        "gemini-3.8-flash",
        [_entry(image_path, "shot"), _entry(unknown, "notes")],
        catalog=model_catalog,
    )

    assert pack is not None
    # meiva:note
    # The leading notice is one complete `<attachment>` block; the caption lines
    # follow it outside the note, each directly before its media block. The tag pair never
    # adds or moves a block.
    # meiva:link meiva_harness/agent/messages/docs/message-format.md
    assert [b.get("type") for b in pack.blocks] == ["text", "text", "image_url", "text"]
    assert pack.blocks[0] == {
        "type": "text",
        "text": "<attachment>\nFiles attached during this turn:\n</attachment>",
    }
    line1 = pack.blocks[1]["text"]
    assert isinstance(line1, str) and line1.startswith("- [1] example.png (image/png,")
    assert isinstance(line1, str) and '— "shot"' in line1
    assert pack.blocks[2] == {
        "type": "image_url",
        "image_url": {"url": f"data:image/png;base64,{base64.b64encode(image_bytes).decode()}"},
    }
    line3 = pack.blocks[3]["text"]
    assert isinstance(line3, str) and "not delivered: unknown media suffix" in line3


def test_gemini_video_uses_the_media_block_shape(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    video_path = tmp_path / "clip.mp4"
    video_bytes = b"minimal-mp4"
    video_path.write_bytes(video_bytes)

    pack = pack_attachments("gemini-3.8-flash", [_entry(video_path)], catalog=model_catalog)

    assert pack is not None
    assert pack.blocks[2] == {"type": "media", "mime_type": "video/mp4", "data": video_bytes}


def test_claude_pdf_uses_an_anthropic_document_block(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    pdf_path = tmp_path / "report.pdf"
    pdf_bytes = b"%PDF-1.7"
    pdf_path.write_bytes(pdf_bytes)

    pack = pack_attachments("claude-sonnet-5", [_entry(pdf_path)], catalog=model_catalog)

    assert pack is not None
    assert pack.blocks[2] == {
        "type": "document",
        "source": {
            "type": "base64",
            "media_type": "application/pdf",
            "data": base64.b64encode(pdf_bytes).decode(),
        },
    }


def test_bad_files_are_skipped_without_aborting_the_pack(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    missing = tmp_path / "missing.png"
    directory = tmp_path / "directory"
    directory.mkdir()
    unknown = tmp_path / "notes.txt"
    unknown.write_text("not media")

    pack = pack_attachments(
        "gemini-3.8-flash",
        [_entry(missing), _entry(directory), _entry(unknown)],
        catalog=model_catalog,
    )

    assert pack is not None
    assert [b.get("type") for b in pack.blocks] == ["text", "text", "text", "text"]
    assert [reason for _, reason in pack.skipped] == [
        "file does not exist",
        "not a regular file",
        "unknown media suffix",
    ]


def test_uniform_and_provider_specific_size_caps_are_rechecked(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    uniform = tmp_path / "uniform.mp4"
    uniform.write_bytes(b"x" * (ATTACH_MAX_FILE_BYTES + 1))
    claude_image = tmp_path / "claude.png"
    claude_image.write_bytes(b"x" * (10 * 1024 * 1024 + 1))

    gemini_pack = pack_attachments("gemini-3.8-flash", [_entry(uniform)], catalog=model_catalog)
    claude_pack = pack_attachments("claude-sonnet-5", [_entry(claude_image)], catalog=model_catalog)

    assert gemini_pack is not None
    assert claude_pack is not None
    assert gemini_pack.skipped[0][1] == "file exceeds 20 MiB limit"
    assert claude_pack.skipped[0][1] == "file exceeds 10 MiB limit"


def test_claude_attach_policy_size_limits(tmp_path: Path, *, model_catalog: ModelCatalog) -> None:
    oversized_image = tmp_path / "oversized.png"
    oversized_pdf = tmp_path / "oversized.pdf"
    delivered_image = tmp_path / "delivered.png"
    _padded_png(oversized_image, 11 * 1024 * 1024)
    oversized_pdf.write_bytes(b"x" * (33 * 1024 * 1024))
    _padded_png(delivered_image, 9 * 1024 * 1024)

    pack = pack_attachments(
        "claude-sonnet-5",
        [_entry(oversized_image), _entry(oversized_pdf), _entry(delivered_image)],
        catalog=model_catalog,
    )

    assert pack is not None
    assert pack.delivered == [str(delivered_image.resolve())]
    assert [reason for _, reason in pack.skipped] == [
        "file exceeds 10 MiB limit",
        "file exceeds 20 MiB limit",
    ]


def test_core_size_ceiling_precedes_provider_policy_limits(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    model_name = "deepseek-flash"
    oversized_image = tmp_path / "oversized.png"
    delivered_image = tmp_path / "delivered.png"
    _padded_png(oversized_image, 21 * 1024 * 1024)
    _padded_png(delivered_image, 9 * 1024 * 1024)

    pack = pack_attachments(
        model_name,
        [_entry(oversized_image), _entry(delivered_image)],
        catalog=model_catalog,
    )

    assert pack is not None
    assert pack.delivered == [str(delivered_image.resolve())]
    assert [reason for _, reason in pack.skipped] == ["file exceeds 20 MiB limit"]


def test_provider_without_attach_policy_uses_core_size_and_dimension_defaults(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    oversized_image = tmp_path / "oversized.png"
    delivered_image = tmp_path / "delivered.png"
    _padded_png(oversized_image, ATTACH_MAX_FILE_BYTES + 1)
    _padded_png(delivered_image, ATTACH_MAX_FILE_BYTES, dimensions=(9000, 1))

    pack = pack_attachments(
        "gpt-5.6-sol", [_entry(oversized_image), _entry(delivered_image)], catalog=model_catalog
    )

    assert pack is not None
    assert pack.delivered == [str(delivered_image.resolve())]
    assert [reason for _, reason in pack.skipped] == ["file exceeds 20 MiB limit"]


def test_deepseek_attach_policy_switches_dimension_tier_at_image_15(
    tmp_path: Path,
    *,
    model_catalog: ModelCatalog,
) -> None:
    model_name = "deepseek-flash"
    entries: list[AttachEntry] = []
    for index in range(1, 14):
        path = tmp_path / f"image-{index}.png"
        _png(path)
        entries.append(_entry(path))
    image_14 = tmp_path / "image-14.png"
    _png(image_14, (8001, 1))
    entries.append(_entry(image_14))
    image_15 = tmp_path / "image-15.png"
    _png(image_15, (4097, 1))
    entries.append(_entry(image_15))

    pack = pack_attachments(model_name, entries, catalog=model_catalog, max_files_per_turn=15)

    assert pack is not None
    assert str(image_14.resolve()) in pack.delivered
    assert pack.skipped == [
        (str(image_15.resolve()), "image (4097x1 px) exceeds 4096 px dimension limit")
    ]


def test_builtin_provider_bindings_own_attach_policy(*, model_catalog: ModelCatalog) -> None:
    assert model_catalog.bindings["claude-"].attach == AttachPolicy(
        file_size_limits={"image": 10 * 1024 * 1024, "pdf": 32 * 1024 * 1024},
        image_dimension_tiers=((1, 8000), (2, 3000)),
        pdf_document_block=True,
    )
    assert model_catalog.bindings["deepseek-"].attach == AttachPolicy(
        file_size_limits={"image": 32 * 1024 * 1024},
        image_dimension_tiers=((1, 8192), (15, 4096)),
    )
    assert model_catalog.bindings["gpt-"].attach is None


def test_per_turn_file_count_and_total_byte_caps_keep_first_entries(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    count_entries: list[AttachEntry] = []
    for index in range(ATTACH_MAX_FILES_PER_TURN + 1):
        path = tmp_path / f"clip-{index}.mp4"
        path.write_bytes(b"x")
        count_entries.append(_entry(path))

    count_pack = pack_attachments("gemini-3.8-flash", count_entries, catalog=model_catalog)

    assert count_pack is not None
    assert len(count_pack.delivered) == ATTACH_MAX_FILES_PER_TURN
    assert count_pack.skipped[-1][1] == "turn already has 8 delivered files"

    size_entries: list[AttachEntry] = []
    file_size = ATTACH_MAX_TOTAL_BYTES // 3 + 1
    for index in range(3):
        path = tmp_path / f"large-{index}.mp4"
        path.write_bytes(b"x" * file_size)
        size_entries.append(_entry(path))

    size_pack = pack_attachments("gemini-3.8-flash", size_entries, catalog=model_catalog)

    assert size_pack is not None
    assert len(size_pack.delivered) == 2
    assert size_pack.skipped[-1][1] == "would exceed 48 MiB total limit"


def test_image_dimensions_and_model_capabilities_are_enforced(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    model_name = "deepseek-flash"
    huge_image = tmp_path / "huge.png"
    Image.new("1", (9000, 9000)).save(huge_image)
    ordinary_image = tmp_path / "ordinary.png"
    _png(ordinary_image)
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"video")

    deepseek_pack = pack_attachments(model_name, [_entry(huge_image)], catalog=model_catalog)
    claude_pack = pack_attachments("claude-sonnet-5", [_entry(huge_image)], catalog=model_catalog)
    text_only_pack = pack_attachments("glm-5.3", [_entry(ordinary_image)], catalog=model_catalog)
    claude_video_pack = pack_attachments("claude-sonnet-5", [_entry(video)], catalog=model_catalog)

    assert deepseek_pack is not None
    assert claude_pack is not None
    assert text_only_pack is not None
    assert claude_video_pack is not None
    assert deepseek_pack.skipped[0][1] == "image (9000x9000 px) exceeds 8192 px dimension limit"
    assert claude_pack.skipped[0][1] == "image (9000x9000 px) exceeds 8000 px dimension limit"
    assert text_only_pack.skipped[0][1] == "your model cannot receive image"
    assert claude_video_pack.skipped[0][1] == "your model cannot receive video"


def test_non_claude_pdf_uses_generic_media_block(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    pdf_path = tmp_path / "report.pdf"
    pdf_bytes = b"%PDF-1.7"
    pdf_path.write_bytes(pdf_bytes)

    pack = pack_attachments("gemini-3.8-flash", [_entry(pdf_path)], catalog=model_catalog)

    assert pack is not None
    assert pack.blocks[2] == {
        "type": "media",
        "mime_type": "application/pdf",
        "data": pdf_bytes,
    }


def test_caption_numbers_entries_and_sanitizes_labels(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    image_path = tmp_path / "example.png"
    _png(image_path)
    unknown = tmp_path / "notes.txt"
    unknown.write_text("not media")

    pack = pack_attachments(
        "gemini-3.8-flash",
        [_entry(image_path, " screenshot\nfor\x00 review "), _entry(unknown, "notes")],
        catalog=model_catalog,
    )

    assert pack is not None
    assert "[1] example.png (image/png," in pack.text
    assert '— "screenshotfor review"' in pack.text
    assert "[2] notes.txt (unknown," in pack.text
    assert "not delivered: unknown media suffix" in pack.text
    assert "\nfor" not in pack.text
    assert "\x00" not in pack.text


def test_empty_and_all_skipped_entries_preserve_the_text_notice(
    tmp_path: Path, *, model_catalog: ModelCatalog
) -> None:
    image_path = tmp_path / "example.png"
    _png(image_path)

    assert pack_attachments("gemini-3.8-flash", [], catalog=model_catalog) is None

    pack = pack_attachments("glm-5.3", [_entry(image_path)], catalog=model_catalog)

    assert pack is not None
    # meiva:note
    # The notice block keeps its complete `<attachment>` envelope; the skipped entry's caption follows.
    # meiva:link meiva_harness/agent/messages/docs/message-format.md
    assert [b.get("type") for b in pack.blocks] == ["text", "text"]
    assert pack.text.startswith("<attachment>\nFiles attached during this turn:\n</attachment>")
    assert pack.text.endswith("cannot receive image")
    assert pack.delivered == []
    assert pack.skipped == [(str(image_path.resolve()), "your model cannot receive image")]
    assert "not delivered: your model cannot receive image" in pack.text


def test_media_types_use_registry_then_plugin_vision_fallback(
    add_bindings: AddBindings, *, model_catalog: ModelCatalog
) -> None:
    binding = ProviderBinding(
        prefix="attachment-plugin-",
        display_name="Attachment plugin",
        key_env="ATTACHMENT_PLUGIN_API_KEY",
        build=lambda _ctx: FakeListChatModel(responses=["unused"]),
        vision=True,
    )
    model_catalog = add_bindings(model_catalog, {binding.prefix: binding})

    assert media_types_for_model(
        "gemini-3.8-flash",
        models=model_catalog.models,
        vision_prefixes={
            prefix: binding.vision for prefix, binding in model_catalog.bindings.items()
        },
    ) == frozenset({"image", "pdf", "audio", "video"})
    assert media_types_for_model(
        "attachment-plugin-unregistered",
        models=model_catalog.models,
        vision_prefixes={
            prefix: binding.vision for prefix, binding in model_catalog.bindings.items()
        },
    ) == frozenset({"image"})
    assert media_types_for_model(
        "kimi-unknown-x",
        models=model_catalog.models,
        vision_prefixes={
            prefix: binding.vision for prefix, binding in model_catalog.bindings.items()
        },
    ) == frozenset({"image"})
    assert (
        media_types_for_model(
            "deepseek-unknown-x",
            models=model_catalog.models,
            vision_prefixes={
                prefix: binding.vision for prefix, binding in model_catalog.bindings.items()
            },
        )
        == frozenset()
    )


# meiva:note
# Drive the pure plan with scripted answers instead of a filesystem: `answers` maps a request to
# the observation the world would give, and the requests the plan made come back in order, so a
# test can assert what the plan asked for as well as what it packed.
def _drive(
    model: str,
    entries: list[AttachEntry],
    answers: dict[PackRequest, Observation],
    *,
    catalog: ModelCatalog,
) -> tuple[list[PackRequest], AttachmentPack | None]:
    plan = plan_attachments(model, entries, catalog=catalog)
    asked: list[PackRequest] = []
    try:
        request = next(plan)
        while True:
            asked.append(request)
            request = plan.send(answers[request])
    except StopIteration as finished:
        return asked, finished.value


def _stat(path: str, size: int, *, regular: bool = True) -> StatObserved:
    return StatObserved(outcome="stat", path=path, is_regular=regular, size=size)


def test_the_plan_asks_for_dimensions_and_bytes_only_after_the_cheap_checks_pass(
    *, model_catalog: ModelCatalog
) -> None:
    entry = AttachEntry(path="/files/a.png", label=None)
    asked, pack = _drive(
        "gemini-3.8-flash",
        [entry],
        {
            StatRequest("/files/a.png"): _stat("/files/a.png", 3),
            DimensionsRequest("/files/a.png"): DimensionsObserved((2, 2)),
            ReadRequest("/files/a.png"): ReadObserved(b"png"),
        },
        catalog=model_catalog,
    )

    assert asked == [
        StatRequest("/files/a.png"),
        DimensionsRequest("/files/a.png"),
        ReadRequest("/files/a.png"),
    ]
    assert pack is not None and pack.delivered == ["/files/a.png"]


def test_a_file_over_the_size_ceiling_is_never_opened(*, model_catalog: ModelCatalog) -> None:
    entry = AttachEntry(path="/files/big.png", label=None)

    asked, pack = _drive(
        "gemini-3.8-flash",
        [entry],
        {StatRequest("/files/big.png"): _stat("/files/big.png", ATTACH_MAX_FILE_BYTES + 1)},
        catalog=model_catalog,
    )

    assert asked == [StatRequest("/files/big.png")]
    assert pack is not None
    assert [reason for _, reason in pack.skipped] == ["file exceeds 20 MiB limit"]


def test_an_image_whose_dimensions_cannot_be_read_is_skipped_unread(
    *, model_catalog: ModelCatalog
) -> None:
    entry = AttachEntry(path="/files/broken.png", label=None)

    asked, pack = _drive(
        "gemini-3.8-flash",
        [entry],
        {
            StatRequest("/files/broken.png"): _stat("/files/broken.png", 10),
            DimensionsRequest("/files/broken.png"): DimensionsObserved(None),
        },
        catalog=model_catalog,
    )

    assert ReadRequest("/files/broken.png") not in asked
    assert pack is not None
    assert [reason for _, reason in pack.skipped] == ["cannot read image dimensions"]


def test_a_read_that_fails_is_skipped_and_frees_the_turn_for_the_next_entry(
    *, model_catalog: ModelCatalog
) -> None:
    first = AttachEntry(path="/files/a.mp4", label=None)
    second = AttachEntry(path="/files/b.mp4", label=None)

    _, pack = _drive(
        "gemini-3.8-flash",
        [first, second],
        {
            StatRequest("/files/a.mp4"): _stat("/files/a.mp4", 5),
            ReadRequest("/files/a.mp4"): ReadObserved(None),
            StatRequest("/files/b.mp4"): _stat("/files/b.mp4", 5),
            ReadRequest("/files/b.mp4"): ReadObserved(b"video"),
        },
        catalog=model_catalog,
    )

    assert pack is not None
    assert pack.delivered == ["/files/b.mp4"]
    assert [reason for _, reason in pack.skipped] == ["cannot read file"]


def test_stat_outcomes_that_are_not_a_file_become_captioned_skips(
    *, model_catalog: ModelCatalog
) -> None:
    entries = [AttachEntry(path=f"/files/{name}", label=None) for name in ("a", "b", "c", "d")]
    answers: dict[PackRequest, Observation] = {
        StatRequest("/files/a"): StatObserved(outcome="invalid_path", path="/files/a"),
        StatRequest("/files/b"): StatObserved(outcome="missing", path="/files/b"),
        StatRequest("/files/c"): StatObserved(outcome="unstatable", path="/files/c"),
        StatRequest("/files/d"): _stat("/files/d", 0, regular=False),
    }

    asked, pack = _drive("gemini-3.8-flash", entries, answers, catalog=model_catalog)

    assert all(isinstance(request, StatRequest) for request in asked)
    assert pack is not None
    assert [reason for _, reason in pack.skipped] == [
        "invalid file path",
        "file does not exist",
        "cannot stat file",
        "not a regular file",
    ]


def test_every_suffix_of_the_shared_table_is_one_of_the_catalog_media_types() -> None:
    types = {media_type_for_mime(mime) for mime in ATTACH_MEDIA_MIME.values()}

    assert types == {"image", "pdf", "audio", "video"}


def test_file_size_error_applies_the_shared_ceiling_then_the_provider_limit(
    *, model_catalog: ModelCatalog
) -> None:
    assert file_size_error("deepseek-flash", "image", 1024, catalog=model_catalog) is None
    assert "20" in (
        file_size_error("deepseek-flash", "image", ATTACH_MAX_FILE_BYTES + 1, catalog=model_catalog)
        or ""
    )
