# meiva:note
# The model call behind one `meiva.understand` target, decided from values: with which build
# options the routed model is built, how a file's suffix classifies it, and which configuration is
# refused before any model is built. Which model answers is `routing.py`; what content it receives
# is `content.py`. Every model goes through the same provider factory as every other LLM path.
# The shell in `answer.py` reads the files, builds the model and invokes it.
# meiva:link meiva/understand/README.md

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort, effort_note
from base.lm.attach.constants import ATTACH_MEDIA_MIME
from base.lm.understand.errors import UnderstandError
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.sdk.understand.planning.routing import ROUTE_ORDER

__all__ = [
    "BuildOptions",
    "EffortChoice",
    "MediaSettings",
    "ModelCall",
    "media_mime",
    "plan_call",
    "plan_text_call",
    "supported_media_suffixes",
]

# meiva:note
# Gemini media-resolution vocabulary (mapped by the gemini provider branch); validated here so an
# invalid setting fails fast with the setting's name before any model call.
_MEDIA_RESOLUTION_LEVELS = frozenset({"low", "medium", "high"})


# meiva:note
# The configured Gemini media knobs: resolution and an optional endpoint override for a self-hosted
# relay. They apply only to a media call a Gemini model answers.
@dataclass(frozen=True)
class MediaSettings:
    resolution: str
    base_url: str | None


# meiva:note
# The effort the caller asked for, None when it named none, and the one configured for each content
# type.
@dataclass(frozen=True)
class EffortChoice:
    asked: str | None
    configured: Mapping[str, str]


# meiva:note
# What the provider factory is asked to build the chat model with. The media fields stay None
# unless a Gemini model answers a media call, which is what the factory defaults them to.
@dataclass(frozen=True)
class BuildOptions:
    reasoning_effort: str
    timeout: float
    media_resolution: str | None
    media_thinking_level: str | None
    base_url: str | None


# meiva:note
# One model call: the model, how it is built, how a failure labels itself, and the usage source
# of the `llm_usage` row (`understand` for text, `understand.<type>` for media, named by the
# richest type of the content). `effort_note` ends the answer when the model ran at another effort.
@dataclass(frozen=True)
class ModelCall:
    model: str
    desc: str
    usage_source: str
    build: BuildOptions
    effort_note: str


# meiva:note
# A suffix maps to a media MIME type, or None when the file is read as UTF-8 text instead: so
# .txt, .md, .csv, .json, .py and extensionless files all flow through the text path.
def media_mime(suffix: str) -> str | None:
    return ATTACH_MEDIA_MIME.get(suffix.lower())


def supported_media_suffixes() -> list[str]:
    return sorted(ATTACH_MEDIA_MIME)


# meiva:note
# The effort `model` runs at over content of `content_type`, and the line that tells the caller about
# a change. A caller that named no effort gets the configured one, with nothing to tell; an effort
# the model does not have becomes its nearest one, since the caller did not choose the model.
def _effort(
    catalog: ModelCatalog, model: str, content_type: str, effort: EffortChoice, *, can_stop: bool
) -> tuple[str, str]:
    asked = effort.asked
    used = catalog.effort_for(model, effort.configured[content_type] if asked is None else asked)
    if used == ReasoningEffort.NONE and not can_stop:
        used = (catalog.models[model].effort_levels or (used,))[0]
    return used, "" if asked is None else effort_note(model, asked, used)


# meiva:note
# The call over a text-only content list.
def plan_text_call(
    catalog: ModelCatalog,
    text_model: str,
    *,
    timeout: float,
    effort: EffortChoice,
) -> ModelCall:
    used, note = _effort(catalog, text_model, "text", effort, can_stop=True)
    return ModelCall(
        model=text_model,
        desc=f"{text_model}, text",
        usage_source="understand",
        build=BuildOptions(
            reasoning_effort=used,
            timeout=timeout,
            media_resolution=None,
            media_thinking_level=None,
            base_url=None,
        ),
        effort_note=note,
    )


# meiva:note
# The call `model` (chosen by `route`) makes over content of `types`; the types label a failure, and
# the richest of them names the configured effort. All-text content is a text call. A media call on a
# Gemini model carries the Gemini knobs, with the effort as its thinking level: Gemini cannot turn
# thinking off, so `none` is its lowest level. On any other model `effort` rides the build options
# like a text call.
#
# Raises:
#     UnderstandError: a Gemini media call's configured resolution is not one of low/medium/high.
def plan_call(
    catalog: ModelCatalog,
    model: str,
    types: frozenset[str],
    *,
    timeout: float,
    effort: EffortChoice,
    settings: MediaSettings,
) -> ModelCall:
    richest = next(t for t in ROUTE_ORDER if t in types)
    if richest == "text":
        return plan_text_call(catalog, model, timeout=timeout, effort=effort)
    gemini = catalog.provider_key_of(model) == "gemini"
    if gemini and settings.resolution not in _MEDIA_RESOLUTION_LEVELS:
        raise UnderstandError(
            f"invalid MEDIA_RESOLUTION={settings.resolution!r} — "
            f"must be one of {sorted(_MEDIA_RESOLUTION_LEVELS)}"
        )
    used, note = _effort(catalog, model, richest, effort, can_stop=not gemini)
    return ModelCall(
        model=model,
        desc=f"{model}, {'+'.join(t for t in ROUTE_ORDER if t in types)}",
        usage_source=f"understand.{richest}",
        build=BuildOptions(
            reasoning_effort=used,
            timeout=timeout,
            media_resolution=settings.resolution if gemini else None,
            media_thinking_level=used if gemini else None,
            base_url=settings.base_url if gemini else None,
        ),
        effort_note=note,
    )
