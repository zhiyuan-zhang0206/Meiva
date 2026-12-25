from __future__ import annotations

from typing import cast

from base.host.boundary.json_values import is_object_dict
from meiva_meta_harness.host.permissions_helper.client import (
    HelperFactory,
    PermissionsHelperClient,
    PingResult,
)

__all__ = ["ScriptedHelper", "serve"]


class ScriptedHelper:
    def __init__(self, **script: object) -> None:
        self._script = script
        self.calls: list[str] = []

    def _answer(self, method: str, *args: object) -> object:
        self.calls.append(method)
        if method not in self._script:
            raise AssertionError(f"the scripted helper was asked for unscripted {method!r}")
        answer = self._script[method]
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return answer(*args)
        return answer

    def ping(self) -> PingResult:
        answer = self._answer("ping")
        assert is_object_dict(answer)
        return cast(PingResult, answer)


def serve(helper: ScriptedHelper | PermissionsHelperClient) -> HelperFactory:
    client = cast(PermissionsHelperClient, helper)
    return lambda: client
