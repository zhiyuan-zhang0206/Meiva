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
from base.lm.pricing import ModelPrice, PriceBook, parse_catalog
from base.lm.pricing.archive import load_archive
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


# meiva:note
# One archive entry holding the given rates at every instant and input size.
def fixture_price(vendor: str, **rates: float) -> ModelPrice:
    entry: dict[str, object] = {
        "vendor": vendor,
        "source_url": "https://example.com/pricing",
        "source_checked_at": "2026-10-11",
        "periods": [
            {
                "effective_from": None,
                "effective_until": None,
                "tiers": [
                    {
                        "input_tokens_min": 0,
                        "input_tokens_max": None,
                        "rates": {"input": 1.0, "cache_read": 0.1, "output": 3.0, **rates},
                        "utc_daily_overrides": [],
                    }
                ],
            }
        ],
    }
    document: dict[str, object] = {
        "schema_version": 2,
        "catalog_version": "fixture",
        "currency": "USD",
        "unit_tokens": 1_000_000,
        "models": {"fixture": entry},
    }
    return parse_catalog(document)["fixture"]


# meiva:note
# The shipped archive plus fixture entries, keyed like archive entries.
def price_book_with(entries: Mapping[str, ModelPrice]) -> PriceBook:
    return PriceBook({**load_archive(), **entries})


def decision_prices() -> PriceBook:
    """The shipped archive plus one price for every other model id."""
    return price_book_with(
        {"*": fixture_price("fakevendor", input=1.0, cache_read=1.0, output=0.0)}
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
    )


def catalog_with(binding: DecisionBinding, **kwargs: object) -> DecisionCatalog:
    return DecisionCatalog.of((provider(binding, **kwargs),), decision_prices())  # pyright: ignore[reportArgumentType]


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
