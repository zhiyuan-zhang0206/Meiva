"""Browser session replies and the browser HTTP error envelope."""

from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

REQUEST_VERIFICATION_FAILED = "request_verification_failed"


class AuthAck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    ok: Literal[True]


class AuthCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    authenticated: bool


class BrowserError(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        json_schema_extra={
            "not": {
                "type": "object",
                "properties": {"error": {"type": "null"}, "code": {"type": "null"}},
            }
        },
    )

    error: str | None = None
    code: str | None = None
    retryable: bool | None = None

    @model_validator(mode="after")
    def require_error(self) -> Self:
        if self.error is None and self.code is None:
            raise ValueError("A browser error requires a message or code")
        return self

    def wire(self) -> dict[str, object]:
        return self.model_dump(mode="json", exclude_none=True)
