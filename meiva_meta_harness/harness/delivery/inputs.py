from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

# meiva:note
# One input handed to a harness foreground: our own id for it (`key`), its text and its images.
# The key is what every later event names, so it must be unique per input and stable across a
# re-delivery. Validation happens here, once, at the boundary: an adapter never sees an input that
# has no key, no content, or an image the protocol cannot carry, and it never repairs one.
# meiva:link meiva_meta_harness/harness/docs/delivery.md
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_INPUT_IMAGE_BYTES = 15 * 1024 * 1024
IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


@dataclass(frozen=True, slots=True)
class ImageBlock:
    mime_type: str
    data_base64: str

    def __post_init__(self) -> None:
        if self.mime_type not in IMAGE_MIME_TYPES:
            raise ValueError(f"unsupported image type {self.mime_type!r}")
        try:
            decoded = base64.b64decode(self.data_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("image data is not valid base64") from exc
        if not decoded:
            raise ValueError("image data is empty")


@dataclass(frozen=True, slots=True)
class TextBlock:
    text: str

    def __post_init__(self) -> None:
        if not self.text.strip():
            raise ValueError("a text block needs text")


InputBlock = TextBlock | ImageBlock


# meiva:note
# What one input holds is an ordered sequence of blocks, text and images: a wake's messages each
# become a text block with the images that belong to the message right behind it. Each adapter
# sends the ordered blocks through its native protocol.
@dataclass(frozen=True, slots=True)
class HarnessInput:
    key: str
    blocks: tuple[InputBlock, ...]
    accepted_input_watermark: int = 0

    def __post_init__(self) -> None:
        if not self.key.strip():
            raise ValueError("an input needs a key")
        if not self.blocks:
            raise ValueError("an input needs text or an image")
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

    # meiva:note
    # The same input with its first text block rewritten (what rides in front of the first message:
    # the handoff, a reminder). An input that opens with an image gets the rewrite of "" as a text
    # block of its own in front.
    def with_lead_text(self, rewrite: Callable[[str], str]) -> HarnessInput:
        first = self.blocks[0]
        if isinstance(first, TextBlock):
            return replace(self, blocks=(TextBlock(rewrite(first.text)), *self.blocks[1:]))
        lead = rewrite("")
        return replace(self, blocks=(*((TextBlock(lead),) if lead.strip() else ()), *self.blocks))


type InputPreparation = Callable[[HarnessInput], HarnessInput]


# meiva:note
# A batch is delivered in order and its keys name its members, so a repeated key would make two
# inputs indistinguishable in every later event.
def validated_batch(inputs: Sequence[HarnessInput]) -> tuple[HarnessInput, ...]:
    batch = tuple(inputs)
    if not batch:
        raise ValueError("a delivery needs at least one input")
    keys = [item.key for item in batch]
    if len(set(keys)) != len(keys):
        raise ValueError("input keys in one delivery must be unique")
    return batch
