from __future__ import annotations

__all_for_meiva__ = [
    "SearchResult",
    "fetch",
    "search",
]

from dataclasses import dataclass
from typing import Literal

from base.batching.batch_plan import DEFAULT_BATCH_MAX_CONCURRENT
from base.lm.web import plans
from base.lm.web.http.errors import FetchError as FetchError
from base.lm.web.http.errors import SearchError as SearchError
from base.lm.web.http.errors import WebError as WebError


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str
    kind: str = "web"

    def __str__(self) -> str:
        return f"[{self.kind}] {self.title}\n  {self.url}\n  {self.snippet}"


# KEEP: `count`'s omission default is the
# per-call convenience value (10 = a compact page); the cap callers cannot
# exceed is `config.BRAVE_MAX_RESULTS` (Brave free tier).
def search(
    queries: list[str], count: int = 10, max_concurrent: int | None = DEFAULT_BATCH_MAX_CONCURRENT
) -> list[list[SearchResult]]:
    """Search each query in parallel.

    `count` caps results per query (at most 20).

    `max_concurrent` caps parallel queries; the default is 12. Pass a positive
    integer to choose a different ceiling.

    Returns:
        One result list per query, in input order.
    """
    plan = plans.plan_search(queries, count, max_concurrent)
    # Imported here: `import meiva` loads this module, and the web stack is not needed until a
    # call is made.
    from base.lm.web.config import search_deps_for
    from base.lm.web.providers.search import run_search
    from meiva.sdk_surface.context import settings as sdk_settings

    rng = sdk_settings.rng()
    deps = search_deps_for(sdk_settings.provider_keys(), rng=rng)
    return [
        [SearchResult(title=h.title, url=h.url, snippet=h.snippet, kind=h.kind) for h in hits]
        for hits in run_search(plan, deps, timers=sdk_settings.clock())
    ]


def fetch(
    targets: list[tuple[str, str]],
    max_chars: int = 50_000,
    effort: Literal["none", "low", "medium", "high", "xhigh", "max"] = "none",
    max_concurrent: int | None = DEFAULT_BATCH_MAX_CONCURRENT,
) -> list[str]:
    """Fetch web pages in parallel and answer a prompt about each.

    Each target is a `(url, prompt)` pair: the page at `url` is read, then a
    model answers `prompt` against its content; `max_chars` caps how much of
    each page the model reads.

    `effort` sets the summarizing model's reasoning depth (default `none`); a model
    without that level runs at its nearest one, and the answer ends with a line
    saying so. `max_concurrent` (default 12) caps parallel fetches.

    Returns:
        One answer per pair, in input order. A pair that failed has
        `[failed] <reason>` in its place; when every pair failed, `FetchError` is
        raised instead.
    """
    plan = plans.plan_fetch(targets, max_chars, effort, max_concurrent)
    from base.api_contracts.harness.arp.jsonl import WebReadRequest
    from meiva.sdk_surface.context import settings
    from meiva.sdk_surface.context.installation.state import require_model_endpoint

    try:
        endpoint = require_model_endpoint()
        return endpoint.execute(
            WebReadRequest(
                version=3,
                type="web_read",
                meiva_home=endpoint.home,
                credentials=dict(settings.provider_keys().secrets),
                overrides=settings.model_overrides(),
                timezone=settings.clock().timezone,
                effort=plan.effort,
                max_concurrent=plan.max_concurrent,
                targets=tuple(plan.targets),
                max_chars=plan.max_chars,
            )
        )
    except RuntimeError as error:
        raise FetchError(str(error)) from error
