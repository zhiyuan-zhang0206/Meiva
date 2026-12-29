# meiva:note
# Search Brave for one query: build the request, send it, and return the hits.

from __future__ import annotations

from base.host.net.resilience import Policy
from base.lm.web.config import SearchDeps
from base.lm.web.http import transport
from base.lm.web.http.errors import SearchError
from base.lm.web.http.policy import WEB_READ_POLICY
from base.lm.web.providers import wire

__all__ = ["search_one"]


def search_one(
    query: str, count: int, deps: SearchDeps, *, policy: Policy = WEB_READ_POLICY
) -> list[wire.Hit]:
    request = wire.brave_request(deps.brave, query, count)
    data = transport.send_json(
        request,
        timeout_s=deps.brave.timeout_s,
        label="Brave Search",
        error_type=SearchError,
        provider_json=False,
        pacer=None,
        rng=deps.rng,
        policy=policy,
    )
    return wire.brave_hits(data)
