# meiva:note
# The pure side of meiva.understand: which model a set of content types is routed to, which model
# call a target becomes, which configuration is refused before a model is built, and how a saved
# answer's filename is slugged. The tests pass values and assert the returned plan; no model, file or
# clock is involved.

from __future__ import annotations

import dataclasses

import pytest

from base.lm.understand.errors import UnderstandError
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.sdk.understand import wiring
from meiva_harness.sdk.understand.outputs import slugify
from meiva_harness.sdk.understand.planning.calls import (
    EffortChoice,
    MediaSettings,
    plan_call,
    plan_text_call,
)
from meiva_harness.sdk.understand.planning.content import MediaPart, content_for
from meiva_harness.sdk.understand.planning.routing import (
    UnderstandModels,
    route,
)

_PNG = b"\x89PNG\r\n\x1a\n"
_DEFAULTS = UnderstandModels(
    text="deepseek-flash",
    image="deepseek-flash",
    pdf="gemini-3.8-flash",
    audio="gemini-3.8-flash",
    video="gemini-3.8-flash",
)


@pytest.fixture
def media_model() -> str:
    return wiring.MODELS.video


def _settings(*, resolution: str = "high", base_url: str | None = None) -> MediaSettings:
    return MediaSettings(resolution, base_url)


def _call(
    catalog: ModelCatalog,
    model: str,
    *,
    types: frozenset[str] = frozenset({"image"}),
    effort: str | None = None,
    settings: MediaSettings | None = None,
    timeout: float = 5.0,
):
    return plan_call(
        catalog,
        model,
        types,
        timeout=timeout,
        effort=EffortChoice(effort, wiring.EFFORTS),
        settings=settings or _settings(),
    )


def _text_call(catalog: ModelCatalog, effort: str | None, timeout: float = 1.0):
    return plan_text_call(
        catalog, "deepseek-flash", timeout=timeout, effort=EffortChoice(effort, wiring.EFFORTS)
    )


def test_a_text_call_names_the_model_and_carries_the_nearest_effort_it_has(
    model_catalog: ModelCatalog,
) -> None:
    call = _text_call(model_catalog, "low", timeout=30.0)

    assert call.model == "deepseek-flash"
    assert call.desc == "deepseek-flash, text"
    assert call.usage_source == "understand"
    assert call.build.reasoning_effort == "high"
    assert "no 'low', so it ran at 'high'" in call.effort_note
    assert call.build.timeout == 30.0
    assert (call.build.media_resolution, call.build.media_thinking_level) == (None, None)
    assert call.build.base_url is None


def test_a_gemini_media_call_thinks_at_the_nearest_level_and_notes_a_change(
    model_catalog: ModelCatalog, media_model: str
) -> None:
    effort = "xhigh"
    level = "high"
    call = _call(model_catalog, media_model, effort=effort)

    assert call.build.media_thinking_level == level
    assert bool(call.effort_note) == (effort != level)


def test_without_an_effort_the_richest_types_configured_one_is_used_and_needs_no_note(
    model_catalog: ModelCatalog,
) -> None:
    model = "gemini-3.8-flash"
    types = {"video"}
    effort = "medium"
    call = _call(model_catalog, model, types=frozenset(types))

    assert call.build.reasoning_effort == effort
    assert call.effort_note == ""


def test_the_usage_source_names_the_richest_type_of_the_content(
    model_catalog: ModelCatalog,
) -> None:
    pdf_and_image = frozenset({"pdf", "image", "text"})

    call = _call(model_catalog, "gemini-3.8-flash", types=pdf_and_image)

    assert call.usage_source == "understand.pdf"
    assert _call(model_catalog, "deepseek-flash", types=frozenset({"text"})).usage_source == (
        "understand"
    )


@pytest.mark.parametrize(
    ("types", "model"),
    [
        ({"image"}, "deepseek-flash"),
        ({"pdf"}, "gemini-3.8-flash"),
    ],
)
def test_the_default_models_route_each_set_of_types(
    model_catalog: ModelCatalog, types: set[str], model: str
) -> None:
    assert route(model_catalog, _DEFAULTS, frozenset(types)) == model


def test_a_model_not_declaring_its_own_type_is_a_configuration_error_naming_the_setting(
    model_catalog: ModelCatalog,
) -> None:
    content_type = "image"
    setting = "MODELS.image"
    models = dataclasses.replace(_DEFAULTS, **{content_type: "text-only-model"})

    with pytest.raises(UnderstandError, match=f"{setting}='.*' does not accept {content_type}"):
        route(model_catalog, models, frozenset({content_type}))


def test_a_gemini_pdf_and_a_claude_pdf_are_built_for_their_provider(
    model_catalog: ModelCatalog,
) -> None:
    parts = [MediaPart("a.pdf", "application/pdf", b"%PDF")]

    [gemini, _] = content_for(model_catalog, "gemini-3.8-flash", parts, "p")
    [claude, _] = content_for(model_catalog, "claude-sonnet-5", parts, "p")

    assert gemini == {"type": "media", "mime_type": "application/pdf", "data": b"%PDF"}
    assert claude["type"] == "document"


def test_the_15th_image_uses_the_multi_image_dimension_tier_of_the_model(
    model_catalog: ModelCatalog,
) -> None:
    parts = [
        *(
            MediaPart(f"shots/{index}.png", "image/png", _PNG, dimensions=(8000, 2))
            for index in range(1, 15)
        ),
        MediaPart("shots/15.png", "image/png", _PNG, dimensions=(4097, 2)),
    ]

    with pytest.raises(
        UnderstandError,
        match=(
            r"'shots/15\.png' cannot be sent to deepseek-flash: "
            r"image \(4097x2 px\) exceeds 4096 px dimension limit"
        ),
    ):
        content_for(model_catalog, "deepseek-flash", parts, "p")


def test_a_slug_is_lowercase_dashed_capped_and_never_empty() -> None:
    assert slugify("  What IS this?  ") == "what-is-this"
    assert slugify("x" * 100) == "x" * 40
    assert slugify("!!!") == "result"
