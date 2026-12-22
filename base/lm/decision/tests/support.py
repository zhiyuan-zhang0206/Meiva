"""Shared helpers of the decision-model tests: fake bindings and catalog construction."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.decision.catalog import DecisionCatalog
from base.lm.decision.provider import DecisionProviderContribution
from base.lm.decision_types import (
    Decision,
    DecisionBinding,
    DecisionBuildContext,
    DecisionModelSpec,
    DecisionResult,
    Question,
)
from base.lm.pricing.catalog import PriceRates
from base.lm.provider_keys import ProviderKeys

MODEL = "fake-1"
KEYS = ProviderKeys({"FAKE_API_KEY": "sk-fake"})


class FakeBinding:
    """Returns the supplied decisions and billed tokens without any network."""

    def __init__(self, decisions: Mapping[str, Decision], tokens: int = 100) -> None:
        self._decisions = decisions
        self._tokens = tokens
        self.calls: list[tuple[str, Mapping[str, Question]]] = []

    async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
        self.calls.append((state, questions))
        return DecisionResult(self._decisions, self._tokens)


def price(rate: float = 1.0) -> PriceRates:
    return PriceRates(
        cache_miss=rate,
        cache_hit=rate,
        output=0.0,
        source_url="https://example.com/pricing",
        source_checked_at="2026-10-11",
        vendor="fakevendor",
    )


def provider(
    binding: DecisionBinding,
    *,
    prefix: str = "fake-",
    key_env: str = "FAKE_API_KEY",
    models: Mapping[str, DecisionModelSpec] | None = None,
    build: Callable[[DecisionBuildContext], DecisionBinding] | None = None,
) -> DecisionProviderContribution:
    rows = models or {MODEL: DecisionModelSpec(context_window=1_000)}
    return DecisionProviderContribution(
        prefix=prefix,
        display_name="Fake",
        key_env=key_env,
        build=build or (lambda _ctx: binding),
        models=rows,
        pricing={model_id: price() for model_id in rows},
    )


def catalog_with(binding: DecisionBinding, **kwargs: object) -> DecisionCatalog:
    return DecisionCatalog.of((provider(binding, **kwargs),))  # pyright: ignore[reportArgumentType]


def _at(body: object, path: tuple[str | int, ...]) -> object:
    node = body
    for step in path:
        if isinstance(step, int):
            assert is_object_list(node)
            node = node[step]
        else:
            assert is_object_dict(node)
            node = node[step]
    return node


def fields_at(body: object, *path: str | int) -> dict[str, object]:
    """The JSON object at ``path`` inside a wire body, for a test to change in place."""
    node = _at(body, path)
    assert is_object_dict(node)
    return node


def items_at(body: object, *path: str | int) -> list[object]:
    """The JSON array at ``path`` inside a wire body, for a test to change in place."""
    node = _at(body, path)
    assert is_object_list(node)
    return node
