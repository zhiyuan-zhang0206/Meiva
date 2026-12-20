"""Shared wire values for the paired Bridge transport."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

PAIRING_HEADER = "X-Meiva-Client-Pairing"
INBOX_HINT = "inbox_hint"


class AdmissionReceipt(BaseModel):
    """Evidence that a provider admitted one native input."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    provider: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
    native_key: Annotated[str, StringConstraints(min_length=1, max_length=256, pattern=r"^[ -~]+$")]
