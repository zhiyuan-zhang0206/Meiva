"""Validated upload references shared by pending and impersonation timelines."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from base.agents.messages.image_dimensions import ImageDimensions
from base.api_contracts.runtime_event import TimelineUploadFile as TimelineUploadFile
from base.host.boundary.json_values import is_object_list

# meiva:note
# Suffix -> MIME for image uploads that can be inlined as native model content.
# Mirrors the image row of `meiva._understand`'s media map; a suffix not listed
# here is not treated as an inlineable image (the claim node never base64-inlines it).
IMAGE_MIME: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


# meiva:note
# MIME type for an image upload name, or None if the suffix/content_type is not an image.
def image_mime_for(name: str, content_type: str | None = None) -> str | None:
    mime = IMAGE_MIME.get(Path(name).suffix.lower())
    if mime is None or content_type is None:
        return mime
    media = content_type.split(";", 1)[0].strip().lower()
    return mime if media == mime else None


def _stored_image_dimensions(item: StoredUploadFile) -> ImageDimensions | None:
    if item.width is None or item.height is None:
        return None
    return ImageDimensions(width=item.width, height=item.height)


def inbound_image_dimensions(
    agent_id: UUID, payload: Mapping[str, object] | None
) -> list[ImageDimensions | None] | None:
    del agent_id
    dims = [_stored_image_dimensions(item) for item in inbound_image_uploads(payload)]
    if not dims or not any(entry is not None for entry in dims):
        return None
    return dims


class StoredUploadFile(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    name: str = Field(min_length=1)
    size: int = Field(ge=0)
    content_type: str = Field(min_length=1)
    batch_id: str = Field(min_length=32, max_length=32)
    ordinal: int = Field(ge=0)
    path: str | None = None
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)

    def url(self, agent_id: UUID) -> str:
        return f"/api/agents/{agent_id}/uploads/{self.batch_id}/{self.ordinal}"


_IMAGE_UPLOADS = TypeAdapter(tuple[StoredUploadFile, ...])


def inbound_image_uploads(payload: Mapping[str, object] | None) -> tuple[StoredUploadFile, ...]:
    if payload is None or "image_uploads" not in payload:
        return ()
    uploads = _IMAGE_UPLOADS.validate_python(payload["image_uploads"])
    validated: list[StoredUploadFile] = []
    for upload in uploads:
        mime = image_mime_for(upload.name, upload.content_type)
        if mime is None:
            raise ValueError(f"unsupported image upload: {upload.name!r}")
        validated.append(upload.model_copy(update={"content_type": mime}))
    return tuple(validated)


def _validate_stored_file(raw: object) -> StoredUploadFile | None:
    try:
        return StoredUploadFile.model_validate(raw)
    except ValidationError:
        return None


def _parse_upload_file(agent_id: UUID, raw: object) -> TimelineUploadFile | None:
    item = _validate_stored_file(raw)
    if item is None:
        return None
    return TimelineUploadFile(
        name=item.name,
        size=item.size,
        content_type=item.content_type,
        url=item.url(agent_id),
        width=item.width,
        height=item.height,
    )


def inbound_upload_files(
    agent_id: UUID, payload: Mapping[str, object] | None
) -> list[TimelineUploadFile] | None:
    raw_files = payload.get("upload_files") if payload else None
    if not is_object_list(raw_files):
        return None
    files = [
        parsed for raw in raw_files if (parsed := _parse_upload_file(agent_id, raw)) is not None
    ]
    return files or None


def kwargs_upload_files(raw: object) -> list[TimelineUploadFile] | None:
    if not is_object_list(raw):
        return None
    files: list[TimelineUploadFile] = []
    for item in raw:
        try:
            files.append(TimelineUploadFile.model_validate(item))
        except ValidationError:
            continue
    return files or None
