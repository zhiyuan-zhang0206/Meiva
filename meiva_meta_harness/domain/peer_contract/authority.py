# meiva:link meiva_meta_harness/domain/peer_contract/docs/peer-contract.md

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID

__all__ = [
    "AuthorityState",
    "AuthorityStatus",
]


class AuthorityStatus(StrEnum):
    ACTIVE = "active"


# meiva:note
# One agent's authority as a host reads it. `host_node` is the agent's host: the host reads it
# from `host_agent_registry.host_node`. A host writes an agent only when it is that host and the
# registry runs the agent as active; `hosted_authority` combines both facts here.
@dataclass(frozen=True, slots=True)
class AuthorityState:
    agent: UUID
    status: AuthorityStatus | None = None
    local_node: str | None = field(default=None, kw_only=True)
    host_node: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.status is not None:
            object.__setattr__(self, "status", AuthorityStatus(self.status))

    @property
    def writable(self) -> bool:
        return (
            self.status is AuthorityStatus.ACTIVE
            and self.local_node is not None
            and self.host_node == self.local_node
        )
