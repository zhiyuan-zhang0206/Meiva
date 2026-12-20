from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Protocol

from base.api_contracts.host.status import subscription_account_key
from base.host.boundary.json_values import is_object_dict

# meiva:note
# The slice of the injected Claude SDK the session drives: one connected client and the option
# class it is constructed with. The test fake carries the same method and class names.
# meiva:link meiva_meta_harness/harness/claude/docs/claude.md


class ClaudeClientProtocol(Protocol):
    @property
    def _transport(self) -> object: ...

    def connect(self) -> Awaitable[None]: ...
    def get_server_info(self) -> Awaitable[object]: ...
    def disconnect(self) -> Awaitable[None]: ...
    def query(self, prompt: str | AsyncIterator[dict[str, object]]) -> Awaitable[None]: ...
    def interrupt(self) -> Awaitable[None]: ...
    def stop_task(self, task_id: str) -> Awaitable[None]: ...
    def receive_messages(self) -> AsyncIterator[object]: ...


class ClaudeSdkProtocol(Protocol):
    @property
    def ClaudeAgentOptions(self) -> Callable[..., object]:  # noqa: N802
        # meiva:note
        # Property name matches the `ClaudeAgentOptions` class exported by `claude_agent_sdk`.
        ...

    @property
    def ClaudeSDKClient(self) -> Callable[..., ClaudeClientProtocol]:  # noqa: N802
        # meiva:note
        # Property name matches the `ClaudeSDKClient` class exported by `claude_agent_sdk`.
        ...


def initialized_subscription_account(info: object) -> str | None:
    """Read the authenticated account from the SDK's cached initialize response."""
    account = info.get("account") if is_object_dict(info) else None
    email = account.get("email") if is_object_dict(account) else None
    if isinstance(email, str) and email.strip():
        return subscription_account_key(email, kind="email")
    return None
