from __future__ import annotations

import json
import sys
from collections.abc import Callable
from io import StringIO

from langchain_core.language_models.chat_models import BaseChatModel
from loguru import logger
from pydantic import TypeAdapter

from base.host.env.agent_slices import ModelOverrides
from base.paths.home import resolve_meiva_home
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.factory import (
    build_chat_model,
)
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import inert_keys


def thinking_roster_model_constructs_with_thinking_disabled(
    model_catalog: ModelCatalog, model: str
) -> None:
    llm = build_chat_model(
        model,
        thinking={"type": "disabled"},
        catalog=model_catalog,
        keys=inert_keys(model_catalog),
        llm_override="",
        overrides=ModelOverrides.from_pins({}),
    )
    assert isinstance(llm, BaseChatModel)


def thinking_unregistered_gemini_thinking_disabled_is_noop(
    model_catalog: ModelCatalog, log_output: StringIO
) -> None:
    model = "gemini-2.5-flash"
    assert model not in model_catalog.models
    from langchain_google_genai import ChatGoogleGenerativeAI

    llm = build_chat_model(
        model,
        thinking={"type": "disabled"},
        catalog=model_catalog,
        keys=inert_keys(model_catalog),
        llm_override="",
        overrides=ModelOverrides.from_pins({}),
    )
    assert isinstance(llm, ChatGoogleGenerativeAI)
    assert llm.thinking_level is None
    assert llm.include_thoughts is None
    assert any(model in line and "ignored" in line for line in log_output.getvalue().splitlines())


def thinking_gemini_3_1_thinking_disabled_maps_to_lowest_declared_level(
    model_catalog: ModelCatalog,
) -> None:
    from langchain_google_genai import ChatGoogleGenerativeAI

    llm = build_chat_model(
        "gemini-3.1-pro-preview",
        thinking={"type": "disabled"},
        catalog=model_catalog,
        keys=inert_keys(model_catalog),
        llm_override="",
        overrides=ModelOverrides.from_pins({}),
    )
    assert isinstance(llm, ChatGoogleGenerativeAI)
    assert llm.thinking_level == "low"
    assert llm.include_thoughts is False


def _model_roster(catalog: ModelCatalog) -> list[str]:
    return [model for rows in catalog.supported_models.values() for model in rows]


def main() -> None:
    case = sys.argv[1]
    if case == "catalog_roster":
        catalog = build_model_catalog(home=resolve_meiva_home())
        sys.stdout.write(json.dumps(_model_roster(catalog)) + "\n")
        return
    keys = TypeAdapter(dict[str, str]).validate_json(sys.argv[2])
    del keys
    catalog = build_model_catalog(home=resolve_meiva_home())
    output = StringIO()
    sink = logger.add(output, diagnose=False)
    try:
        dispatch(case, catalog, output)
    finally:
        logger.remove(sink)


_SIMPLE_CASES: dict[str, Callable[[ModelCatalog], None]] = {
    "thinking_gemini_3_1_thinking_disabled_maps_to_lowest_declared_level": thinking_gemini_3_1_thinking_disabled_maps_to_lowest_declared_level,
}


def dispatch(case: str, catalog: ModelCatalog, output: StringIO) -> None:
    if case == "thinking_roster_model_constructs_with_thinking_disabled":
        thinking_roster_model_constructs_with_thinking_disabled(catalog, sys.argv[3])
    elif case == "thinking_unregistered_gemini_thinking_disabled_is_noop":
        thinking_unregistered_gemini_thinking_disabled_is_noop(catalog, output)
    else:
        _SIMPLE_CASES[case](catalog)


if __name__ == "__main__":
    main()
