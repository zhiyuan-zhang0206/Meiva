from __future__ import annotations

import pytest

from base.host.env.tests.configuration import model_overrides
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import build_chat_model, resolve_override
from meiva_harness.lm.tests.packages.lm.llm_factory.factory_support import (
    FakeLLM,
    install_fake_module,
)
from meiva_harness.lm.tests.packages.model_catalog import inert_keys


class TestResolveOverride:
    def test_no_colon_separator_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match=r"requires 'module\.path:factory_name' form"):
            resolve_override("just_a_module_no_colon", "claude-opus-4-7")

    def test_build_chat_model_respects_override_env(
        self, monkeypatch: pytest.MonkeyPatch, *, model_catalog: ModelCatalog
    ) -> None:
        mod = install_fake_module(monkeypatch, "tests._llm_override_e2e")
        owners: list[int | None] = []

        def build(_model: str, *, agent_id: int | None) -> FakeLLM:
            owners.append(agent_id)
            return FakeLLM()

        mod.__dict__["build"] = build
        from meiva_harness.lm.factory import build_chat_model_bound

        llm = build_chat_model(
            "claude-opus-4-7",
            agent_id=agent_uuid(8),
            catalog=model_catalog,
            keys=inert_keys(model_catalog),
            llm_override="tests._llm_override_e2e:build",
            overrides=model_overrides(),
        )
        assert isinstance(llm, FakeLLM)
        bound, binding = build_chat_model_bound(
            "claude-opus-4-7",
            catalog=model_catalog,
            keys=inert_keys(model_catalog),
            llm_override="tests._llm_override_e2e:build",
            overrides=model_overrides(),
        )
        assert isinstance(bound, FakeLLM)
        assert binding is None
        assert owners == [agent_uuid(8), None]
