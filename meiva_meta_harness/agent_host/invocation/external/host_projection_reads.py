"""Single-table Timeline v4 latest reply reader and runtime record source wiring."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from base.api_contracts.conversation.timeline_v4 import TimelineBodyState
from base.clock import utc_now
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalWrites,
    HostScopeCheck,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_visibility

_STORE = TimelineStoreV4()

type ProjectionSourceResolver = Callable[[UUID, str], ExternalRecordSource | None]


class LatestReplyReader(Protocol):
    async def __call__(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None: ...


@dataclass(frozen=True, slots=True)
class ProjectionReader:
    """Reads the latest materialized `assistant_message` directly from `timeline_items`."""

    writes: HostLocalWrites
    now: Callable[[], datetime] = utc_now
    running_inputs: Callable[[UUID], tuple[int, ...]] | None = None

    async def read_latest_reply(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        """The latest reply shown to the user, for the user's previews and handoffs."""
        return await self._read_latest(agent, authorize, user_facing_only=True)

    async def read_latest_output(self, agent: UUID, *, authorize: HostScopeCheck) -> str | None:
        """The latest text the Agent wrote, also when it is hidden from the user: what a peer reads."""
        return await self._read_latest(agent, authorize, user_facing_only=False)

    async def _read_latest(
        self, agent: UUID, authorize: HostScopeCheck, *, user_facing_only: bool
    ) -> str | None:
        def snapshot() -> str | None:
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                item = _STORE.latest_assistant_message(conn, user_facing_only=user_facing_only)
                if item is None or item.body_state is TimelineBodyState.UNAVAILABLE:
                    return None
                return evaluate_assistant_visibility(item).display_text

        return await asyncio.to_thread(snapshot)

    async def read_linked_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        def read() -> str | None:
            with self.writes.local_turn_transaction(agent, write=False, authorize=authorize) as (
                conn,
                _,
            ):
                row = object_of(
                    conn.execute(
                        "SELECT t.reply_item_id "
                        "FROM host_projected_turn_inputs AS i "
                        "JOIN host_projected_turns AS t ON t.turn_key = i.turn_key "
                        "WHERE i.inbox_id = ?",
                        (inbox_id,),
                    ).fetchone
                )
                match row:
                    case (str() as item_id,):
                        item = _STORE.get_item(conn, item_id)
                        if item is None or item.body_state is TimelineBodyState.UNAVAILABLE:
                            return None
                        return evaluate_assistant_visibility(item).display_text
                    case _:
                        return None

        return await asyncio.to_thread(read)


def projection_sources(
    profile: HostHarnessConfig | None,
) -> dict[str, ExternalRecordSource]:
    if profile is None:
        return {}
    sources: dict[str, ExternalRecordSource] = {}
    claude_home = profile.record_provider_home("claude_code")
    if claude_home is not None:
        sources["claude_code"] = ExternalRecordSource("claude_code", claude_home, profile.workspace)
    codex_home = profile.record_provider_home("codex")
    if codex_home is not None:
        sources["codex"] = ExternalRecordSource("codex", codex_home, profile.workspace)
    agy_home = profile.record_provider_home("antigravity")
    if agy_home is not None:
        sources["antigravity"] = ExternalRecordSource("antigravity", agy_home, profile.workspace)
    return sources


def runtime_projection(
    writes: HostLocalWrites,
    source: ProjectionSourceResolver,
    now: Callable[[], datetime],
) -> ProjectionReader:
    del source
    return ProjectionReader(writes, now=now)
