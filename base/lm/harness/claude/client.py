from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Mapping, Sequence
from pathlib import Path
from typing import Protocol

from base.api_contracts.host.transport.status import subscription_account_key
from base.host.boundary.json_values import is_object_dict, is_object_list

# meiva:note
# The transport boundary `ClaudeSession` drives over stream-json stdio. Production
# uses `ClaudeSubprocessTransport`; tests inject a fake factory matching this
# protocol without monkeypatching.
# meiva:link base/lm/harness/claude/docs/claude.md


class ClaudeTransportProtocol(Protocol):
    @property
    def pid(self) -> int | None: ...

    @property
    def returncode(self) -> int | None: ...

    @property
    def stderr_tail(self) -> str: ...

    def start(self) -> Awaitable[None]: ...

    def write(self, message: Mapping[str, object]) -> Awaitable[None]: ...

    def request(
        self,
        subtype: str,
        payload: Mapping[str, object] | None = None,
        *,
        timeout: float | None = None,
    ) -> Awaitable[dict[str, object]]: ...

    def messages(self) -> AsyncIterator[dict[str, object]]: ...

    def close(self) -> Awaitable[None]: ...


class ClaudeTransportFactory(Protocol):
    def __call__(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environ: Mapping[str, str],
        max_buffer_size: int,
        oom_score_adj: int | None,
    ) -> ClaudeTransportProtocol: ...


def initialized_subscription_account(info: object) -> str | None:
    """Read the authenticated account from the CLI's initialize response."""
    account = info.get("account") if is_object_dict(info) else None
    email = account.get("email") if is_object_dict(account) else None
    if isinstance(email, str) and email.strip():
        return subscription_account_key(email, kind="email")
    return None


# meiva:note
# The configured MCP servers whose tools the model does not have, each with its status. `system/init`
# lists every server the CLI knows. A server it refused to load, for instance because the CLI keeps
# the name for itself, is absent from that list and is reported nowhere else on the stream.
# meiva:link base/lm/harness/claude/docs/claude.md
def unmounted_servers(
    init: Mapping[str, object], configured: Sequence[str]
) -> tuple[tuple[str, str], ...]:
    listed = init.get("mcp_servers")
    statuses = {
        entry.get("name"): str(entry.get("status"))
        for entry in (listed if is_object_list(listed) else [])
        if is_object_dict(entry) and isinstance(entry.get("name"), str)
    }
    found = ((name, statuses.get(name, "missing")) for name in configured)
    return tuple(server for server in found if server[1] != "connected")
