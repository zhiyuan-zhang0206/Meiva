"""Attachment limits and the shared suffix-to-MIME table — a pure-data leaf.

The constants below are read by paths that must not pull the provider stack:
the SDK registration/validation surface (`meiva.sdk_surface.operations.attachments.attachment_transport`), the SDK media
classification (`meiva.understand`), the exec merge validator
(`meiva_harness.agent.graph._attach_merge`), and the turn-boundary packer
(`meiva_harness.lm.attach.packing`) itself. Keep this module import-free; anything that needs
LangChain belongs in `meiva_harness.lm.attach.packing` (startup-laziness
invariant).
"""

from __future__ import annotations

# Moved from meiva._understand so both paths classify binary media identically.
ATTACH_MEDIA_MIME: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska",
    ".m4v": "video/x-m4v",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".pdf": "application/pdf",
}


# meiva:note
# The media type a MIME type of the table above belongs to, in the vocabulary of
# `ModelSpec.media_types` (image / pdf / audio / video). The one place a file's
# MIME type becomes the modality that model capabilities, attach and
# `meiva.understand` routing are checked against.
def media_type_for_mime(mime: str) -> str:
    return "pdf" if mime == "application/pdf" else mime.split("/", maxsplit=1)[0]


# Attachment payload guards: per-file ceiling
# (one file cannot dominate the turn), per-turn count and byte total (a turn's
# media stays bounded before packing), label cap (rides the merged prompt).
# Protective bounds, not cluster tuning knobs.
ATTACH_MAX_FILE_BYTES = 20 * 1024 * 1024
ATTACH_MAX_FILES_PER_TURN = 8
ATTACH_MAX_TOTAL_BYTES = 48 * 1024 * 1024
ATTACH_MAX_LABEL_CHARS = 120
