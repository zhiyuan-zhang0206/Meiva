"""The chunk size is a ratio of the agent model's soft compaction threshold, one definition for all callers."""

from __future__ import annotations

import pytest

from base.agents.history.hierarchy.chunks import chunk_threshold
from base.config import settings
from base.host.boundary.untyped import object_of
from base.host.env.agent_slices import ModelOverrides
from base.lm.catalog import ModelCatalog
from base.lm.context_budget import UnknownModelWindowError, resolve_context_budget

_FLASH = "deepseek-flash"
_HAIKU = "claude-haiku-4-5-20251001"


def test_the_threshold_is_the_ratio_of_each_models_soft_threshold(
    *, model_catalog: ModelCatalog
) -> None:
    for model in (_FLASH, _HAIKU):
        soft = resolve_context_budget(
            model, ModelOverrides.from_pins({}), catalog=model_catalog
        ).soft_compact_tokens
        assert chunk_threshold(
            model, ModelOverrides.from_pins({}), 0.5, catalog=model_catalog
        ) == round(0.5 * soft)
        assert (
            chunk_threshold(model, ModelOverrides.from_pins({}), 1.0, catalog=model_catalog) == soft
        )  # the ratio's upper bound: one soft threshold
    assert chunk_threshold(
        _FLASH, ModelOverrides.from_pins({}), 0.5, catalog=model_catalog
    ) != chunk_threshold(_HAIKU, ModelOverrides.from_pins({}), 0.5, catalog=model_catalog)
    assert (
        chunk_threshold(_FLASH, ModelOverrides.from_pins({}), 0.5, catalog=model_catalog) == 187_000
    )  # the aligned figure for DeepSeek


def test_the_agents_own_soft_threshold_override_wins(*, model_catalog: ModelCatalog) -> None:
    overrides = ModelOverrides.from_pins({"compact_reminder_fraction": 0.2})
    assert (
        chunk_threshold(_FLASH, overrides, 1.0, catalog=model_catalog)
        == resolve_context_budget(_FLASH, overrides, catalog=model_catalog).soft_compact_tokens
    )
    assert chunk_threshold(_FLASH, overrides, 1.0, catalog=model_catalog) < chunk_threshold(
        _FLASH, ModelOverrides.from_pins({}), 1.0, catalog=model_catalog
    )


def test_a_tiny_ratio_never_gives_a_zero_threshold(*, model_catalog: ModelCatalog) -> None:
    assert chunk_threshold(_FLASH, ModelOverrides.from_pins({}), 1e-12, catalog=model_catalog) == 1


def test_an_unknown_model_fails_loudly(*, model_catalog: ModelCatalog) -> None:
    with pytest.raises(UnknownModelWindowError):
        chunk_threshold("no-such-model", ModelOverrides.from_pins({}), 0.5, catalog=model_catalog)


@pytest.mark.parametrize("ratio", [0, -0.1, 1.01])
def test_the_ratio_setting_is_bounded_to_zero_exclusive_one_inclusive(ratio: float) -> None:
    field = type(settings.agent).model_fields["understanding_chunk_ratio"]
    # meiva:note
    # `FieldInfo.default` is `Any` in pydantic's annotations; read it as `object` and narrow.
    default = object_of(getattr, field, "default")
    assert isinstance(default, float) and default == 0.5
    with pytest.raises(ValueError):
        type(settings.agent).model_validate({"MEIVA_UNDERSTANDING_CHUNK_RATIO": ratio})
    type(settings.agent).model_validate({"MEIVA_UNDERSTANDING_CHUNK_RATIO": 1})
