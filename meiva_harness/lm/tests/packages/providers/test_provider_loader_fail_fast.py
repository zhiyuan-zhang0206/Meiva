import sys
from types import TracebackType
from typing import NoReturn

import pytest

from base.paths import meiva_home
from meiva_harness.lm.catalog import CatalogBuilder
from meiva_harness.lm.provider_api import ProviderContribution
from meiva_harness.lm.providers.registry import build_model_catalog


@pytest.mark.parametrize("phase", ["install", "build"])
@pytest.mark.parametrize(
    "error", [TypeError("bad provider code"), ValueError("invalid provider input")]
)
def test_unknown_provider_error_preserves_identity_and_traceback_then_recovers(
    monkeypatch: pytest.MonkeyPatch, phase: str, error: Exception
) -> None:
    original_traceback: list[TracebackType] = []

    def raise_error() -> NoReturn:
        raise error

    def fail() -> NoReturn:
        try:
            raise_error()
        except Exception as raised:
            assert raised.__traceback__ is not None
            original_traceback.append(raised.__traceback__)
            raise

    def fail_build(_builder: CatalogBuilder) -> NoReturn:
        fail()

    original_install = CatalogBuilder.install

    def fail_install(
        builder: CatalogBuilder, owner: str, contribution: ProviderContribution
    ) -> None:
        if owner == "zhipu":
            assert builder.has_bindings
            fail()
        original_install(builder, owner, contribution)

    with monkeypatch.context() as failing:
        if phase == "install":
            failing.setattr(CatalogBuilder, "install", fail_install)
        else:
            failing.setattr(CatalogBuilder, "build", fail_build)

        with pytest.raises(type(error)) as raised:
            build_model_catalog(home=meiva_home())

        assert raised.value is error
        frames: list[TracebackType] = []
        traceback = raised.value.__traceback__
        while traceback is not None:
            frames.append(traceback)
            traceback = traceback.tb_next
        assert original_traceback[0] in frames
        assert "meiva_harness.lm.providers.zhipu.provider" in sys.modules

    corrected = build_model_catalog(home=meiva_home())
    assert {"claude-sonnet-5", "glm-5.2"} <= corrected.models.keys()
