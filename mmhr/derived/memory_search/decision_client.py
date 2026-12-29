# meiva:note
# Thin async HTTPX client for Stage-2 `gemini-decision-2` reranking.
# Imported lazily inside `daemon.build_decision_reranker` so `memory-search`
# keeps `httpx` out of its module-import graph (`test_service_entry_httpx_import_policy`).

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence

import httpx

from base.api_contracts.host.capabilities.memory_search import (
    MemoryContextBlock,
    MemorySearchPurpose,
    RerankCandidate,
    RerankHit,
)
from base.host.boundary.untyped import object_of
from mmhr.derived.memory_search.rerank import (
    DECISIONS_ENDPOINT,
    DECISIONS_MODEL,
    DecisionRerankError,
    build_rerank_payload,
    parse_rerank_probabilities,
    rank_candidates,
)


def _require_ok(response: httpx.Response) -> None:
    if not response.is_success:
        raise DecisionRerankError(f"Gemini Decision 2 HTTP {response.status_code}")


class GeminiDecisionReranker:
    """Single-request Gemini Decision 2 reranker over up to 20 candidate documents."""

    def __init__(
        self,
        *,
        api_key: str,
        timeout_s: float,
        endpoint: str = DECISIONS_ENDPOINT,
        model: str = DECISIONS_MODEL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("GeminiDecisionReranker requires a non-empty api_key")
        self._api_key = api_key.strip()
        self._timeout_s = timeout_s
        self._endpoint = endpoint
        self._model = model
        self._transport = transport

    async def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
        *,
        context_blocks: Sequence[MemoryContextBlock] = (),
        purpose: MemorySearchPurpose = "search",
    ) -> list[RerankHit]:
        del purpose
        if not candidates:
            return []
        payload = build_rerank_payload(
            query,
            candidates,
            context_blocks=context_blocks,
            model=self._model,
        )
        headers = {"x-goog-api-key": self._api_key}
        try:
            async with asyncio.timeout(self._timeout_s):
                async with httpx.AsyncClient(
                    timeout=self._timeout_s, transport=self._transport
                ) as client:
                    async with client.stream(
                        "POST", self._endpoint, json=payload, headers=headers
                    ) as response:
                        _require_ok(response)
                        body = object_of(json.loads, await response.aread())
        except DecisionRerankError:
            raise
        except TimeoutError as exc:
            raise DecisionRerankError(
                f"Gemini Decision 2 exceeded deadline of {self._timeout_s}s"
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise DecisionRerankError(f"Gemini Decision 2 request failed: {exc!r}") from exc
        probabilities = parse_rerank_probabilities(body, len(candidates))
        return rank_candidates(candidates, probabilities)
