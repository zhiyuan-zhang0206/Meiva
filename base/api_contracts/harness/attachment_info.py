"""The attachment metadata shared by Host and SDK clients."""

from typing import Annotated

from pydantic import UUID4, BaseModel, ConfigDict, Field

MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # per file — read-into-memory + disk cap

type AttachmentId = UUID4


class AttachmentInfo(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    id: AttachmentId
    name: Annotated[str, Field(pattern=r"^[^/\\\x00-\x1f]+$")]
    size: Annotated[int, Field(gt=0, le=MAX_UPLOAD_BYTES)]
    content_type: str
