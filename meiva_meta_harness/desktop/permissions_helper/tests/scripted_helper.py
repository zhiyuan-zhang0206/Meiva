from __future__ import annotations

from typing import Any, cast

from meiva_meta_harness.host.permissions_helper.client import (
    HelperAtSocket,
    HelperFactory,
    PermissionsHelperClient,
    PingResult,
)

__all__ = ["ScriptedHelper", "scripted_at", "serve"]


class ScriptedHelper:
    def __init__(self, **script: object) -> None:
        self._script = script
        self.calls: list[str] = []

    def _answer(self, method: str, *args: object) -> Any:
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
        return self._answer("ping")


def serve(helper: ScriptedHelper | PermissionsHelperClient) -> HelperFactory:
    client = cast(PermissionsHelperClient, helper)
    return lambda: client


def scripted_at(helper: ScriptedHelper | PermissionsHelperClient) -> HelperAtSocket:
    client = cast(PermissionsHelperClient, helper)
    return lambda _socket_path: client
