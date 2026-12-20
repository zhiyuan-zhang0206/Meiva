# meiva:note
# Vendor lookup for billed models stays in process.
# meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md


import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.provider_api import ProviderBinding
from meiva_harness.lm.tests.packages.model_catalog import AddBindings


@pytest.mark.parametrize(
    ("model", "vendor"),
    [
        ("claude-sonnet-4", "anthropic"),
        ("deepseek-v4-pro", "deepseek"),
        ("gemini-3.5-flash", "google"),
        ("gpt-5.6-sol", "openai"),
        ("mimo-v2", "xiaomi"),
        ("kimi-k2.7-code", "moonshot"),
        ("glm-5", "zhipu"),
        ("qwen3.8-max", "alibaba"),
        ("jev-1.13.0", "typesafe"),
        ("liquid-d1.2-ultra", "liquid"),
        ("liquid-d1.2", "liquid"),
        ("baseten-bison-1", "baseten"),
        ("drex-max-v1.2", "nace"),
        ("gemini-decision-1", "google"),
        ("gemini-decision-2", "google"),
        ("gpt-6-luna-decisions", "openai"),
        # meiva:note
        # Alibaba family ids nest directly after the stem; a bare dash prefix
        # would miss them, and a non-Alibaba "qwenfoo-*" must not be attributed.
        ("qwenfoo-fast", None),
        ("unregistered-model", None),
    ],
)
def test_vendor_of_model_recognizes_registered_core_and_plugin_prefixes(
    model_catalog: ModelCatalog,
    model: str,
    vendor: str | None,
) -> None:
    # meiva:note
    # Vendor attribution uses registered manufacturer identities without guessing.
    # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
    from meiva_harness.lm.usage import vendor_of_model

    assert vendor_of_model(model, catalog=model_catalog) == vendor


def test_vendor_of_model_uses_registered_plugin_display_name(
    model_catalog: ModelCatalog, add_bindings: AddBindings
) -> None:
    # meiva:note
    # A registered plugin provider contributes its lowercase manufacturer name.
    #
    # The regression this catches is silently skipping a billable plugin call
    # after provider registration has made the model invokable.
    #
    # meiva:link meiva_harness/lm/tests/packages/lm/docs/contracts.md
    from meiva_harness.lm.usage import vendor_of_model

    model_catalog = add_bindings(
        model_catalog,
        {
            "acme-": ProviderBinding(
                prefix="acme-",
                display_name="Acme AI",
                key_env="ACME_API_KEY",
                build=lambda _ctx: FakeListChatModel(responses=["unused"]),
            )
        },
    )

    assert vendor_of_model("acme-fast", catalog=model_catalog) == "acme ai"
