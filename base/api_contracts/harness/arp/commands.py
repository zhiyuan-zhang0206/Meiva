"""ARP delivery payloads for native prompts and external CLI blocks."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import with_config

from base.api_contracts.harness.inputs import MeivaPrompt
from base.api_contracts.harness.results import Count, InputKey
from base.api_contracts.harness.version import ARP_CONFIG, Nonempty

# meiva:note
# One input handed to a harness foreground: our own id for it (`key`), its text and its images.
# The key is what every later event names, so it must be unique per input and stable across a
# re-delivery. Validation happens here, once, at the boundary: an adapter never sees an input that
# has no key, no content, or an image the protocol cannot carry, and it never repairs one.
# meiva:link base/lm/harness/docs/delivery.md
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_INPUT_IMAGE_BYTES = 15 * 1024 * 1024
IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
AUDIO_MIME_TYPES = frozenset(
    {
        "audio/mpeg",
        "audio/mp3",
        "audio/wav",
        "audio/ogg",
        "audio/flac",
        "audio/aac",
        "audio/opus",
        "audio/mp4",
        "audio/x-m4a",
        "audio/webm",
    }
)
VIDEO_MIME_TYPES = frozenset({"video/mp4", "video/webm", "video/quicktime"})
FILE_MIME_TYPES = frozenset({"application/pdf"})


def _validate_media_payload(
    label: str,
    mime_type: str,
    allowed_mimes: frozenset[str],
    data_base64: str,
    uri: str | None = None,
) -> None:
    if mime_type not in allowed_mimes:
        raise ValueError(f"unsupported {label} type {mime_type!r}")
    if uri is not None and not uri.strip():
        raise ValueError(f"{label} uri cannot be blank")
    try:
        decoded = base64.b64decode(data_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{label} data is not valid base64") from exc
    if not decoded:
        raise ValueError(f"{label} data is empty")


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class ImageBlock:
    mime_type: str
    data_base64: str
    type: Literal["image"] = field(default="image", kw_only=True)

    def __post_init__(self) -> None:
        _validate_media_payload("image", self.mime_type, IMAGE_MIME_TYPES, self.data_base64)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class AudioBlock:
    mime_type: str
    data_base64: str
    uri: str | None = field(default=None, kw_only=True)
    type: Literal["audio"] = field(default="audio", kw_only=True)

    def __post_init__(self) -> None:
        _validate_media_payload(
            "audio", self.mime_type, AUDIO_MIME_TYPES, self.data_base64, self.uri
        )


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class VideoBlock:
    mime_type: str
    data_base64: str
    uri: str | None = field(default=None, kw_only=True)
    type: Literal["video"] = field(default="video", kw_only=True)

    def __post_init__(self) -> None:
        _validate_media_payload(
            "video", self.mime_type, VIDEO_MIME_TYPES, self.data_base64, self.uri
        )


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class FileBlock:
    mime_type: str
    data_base64: str
    uri: str | None = field(default=None, kw_only=True)
    type: Literal["file"] = field(default="file", kw_only=True)

    def __post_init__(self) -> None:
        _validate_media_payload("file", self.mime_type, FILE_MIME_TYPES, self.data_base64, self.uri)


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class TextBlock:
    text: str
    type: Literal["text"] = field(default="text", kw_only=True)

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("a text block needs text")


InputBlock = TextBlock | ImageBlock | AudioBlock | VideoBlock | FileBlock


# meiva:note
# What one input holds is an ordered sequence of blocks, text and inline media: a wake's messages
# each become a text block with the attachments that belong to the message right behind it. Each
# adapter sends the ordered blocks through its native protocol. Meiva Harness renders inbox messages
# itself, so its input carries them as `prompt` and the blocks hold only what MMHR says in front of them.
@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class HarnessInput:
    key: InputKey
    blocks: tuple[InputBlock, ...]
    accepted_input_watermark: Count = 0
    prompt: MeivaPrompt | None = field(default=None, kw_only=True)
    type: Literal["input"] = field(default="input", kw_only=True)

    def __post_init__(self) -> None:
        if not self.key.strip():
            raise ValueError("an input needs a key")
        if self.prompt is None and not self.blocks:
            raise ValueError("an input needs text or an attachment")
        if self.accepted_input_watermark < 0:
            raise ValueError("an input watermark cannot be negative")

    # meiva:note
    # One text block, then the images after it: the shape of a single message.
    @classmethod
    def of(cls, key: str, text: str, images: Sequence[ImageBlock] = ()) -> HarnessInput:
        lead = (TextBlock(text),) if text.strip() else ()
        return cls(key, (*lead, *images))

    @property
    def text(self) -> str:
        return "\n\n".join(b.text for b in self.blocks if isinstance(b, TextBlock))

    @property
    def images(self) -> tuple[ImageBlock, ...]:
        return tuple(b for b in self.blocks if isinstance(b, ImageBlock))


@with_config(ARP_CONFIG)
@dataclass(frozen=True, slots=True)
class SteerCommand:
    input: HarnessInput
    turn_id: Nonempty
    generation: Count
    type: Literal["steer"] = field(default="steer", kw_only=True)
