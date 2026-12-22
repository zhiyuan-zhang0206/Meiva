# meiva:note
# Validation of a per-agent config overlay (`config_overlay`, `birth_config`) against the framework
# settings: which keys an overlay may name, their types, ranges and model membership. An overlay
# names framework fields only; extensions carry no per-agent config.
# meiva:link meiva_meta_harness/docs/agents/harness/harness.md

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import TypeGuard

from base.host.env.agent_slices import per_agent_field_names

__all__ = [
    "InvalidConfigOverlay",
    "resolve_overlay_targets",
    "validate_config_overlay",
    "validate_config_overlay_shape",
]


class InvalidConfigOverlay(Exception):  # noqa: N818
    pass


_FRAMEWORK_FIELDS: frozenset[str] = per_agent_field_names() | {"llm_model"}

_BOOL_FIELDS = frozenset(
    {
        "fast_acknowledgement",
        "history_dump_enabled",
        "passive_memory_recall_enabled",
        "prompt_codeact_enabled",
        "prompt_sequential_tool_calls_enabled",
        "skill_recall_enabled",
        "skill_recall_peer_messages",
    }
)
_INT_FIELDS = frozenset(
    {
        "checkpoint_interval",
        "history_dump_keep",
        "memory_inherit_depth",
        "memory_recall_inject_max",
        "skill_recall_max",
        "skill_recall_peer_gate_max_chars",
        "to_user_soft_limit_words",
    }
)
_OPTIONAL_INT_FIELDS = frozenset({"auto_compact_ceiling_tokens", "claude_thinking_budget_tokens"})
_FLOAT_FIELDS = frozenset(
    {
        "exec_timeout_seconds",
        "memory_recall_cosine_pregate",
        "memory_recall_deadline_seconds",
        "memory_recall_inject_threshold",
        "skill_recall_deadline_seconds",
        "skill_recall_peer_gate_deadline_seconds",
        "skill_recall_peer_gate_work_floor",
        "skill_recall_peer_threshold",
        "skill_recall_threshold",
    }
)
_OPTIONAL_FLOAT_FIELDS = frozenset(
    {
        "auto_compact_fraction",
        "compact_reminder_fraction",
        "llm_stream_inter_chunk_timeout_seconds",
        "llm_stream_total_timeout_seconds",
        "llm_stream_ttft_timeout_seconds",
    }
)
_STRING_FIELDS = frozenset({"llm_fatal_provider_error_types", "skill_recall_model"})
_OPTIONAL_STRING_FIELDS = frozenset({"reasoning_effort"})
_LIST_FIELDS = frozenset(
    {
        "sdk_disable",
        "skills_to_expand_at_start",
        "skills_to_inject_into_system_prompt",
        "system_prompt_extra",
    }
)
_CHOICE_FIELDS: dict[str, tuple[str, ...]] = {
    "claude_cache_ttl": ("5m", "1h"),
    "to_user_limit_reminder_cadence": ("once_per_compaction", "every_time"),
}


def resolve_overlay_targets(overlay: Mapping[str, object]) -> tuple[str, ...]:
    for key in overlay:
        if key not in _FRAMEWORK_FIELDS:
            raise InvalidConfigOverlay(
                f"overlay key {key!r} is not in the framework agent settings — typo?"
            )
    return tuple(overlay)


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_string(value: object) -> bool:
    return isinstance(value, str)


def _is_sequence(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, list | tuple)


def _is_string_list(value: object) -> bool:
    return _is_sequence(value) and all(isinstance(item, str) for item in value)


_FIELD_TYPES: dict[str, tuple[str, Callable[[object], bool]]] = {
    **dict.fromkeys(_BOOL_FIELDS, ("a boolean", _is_bool)),
    **dict.fromkeys(_INT_FIELDS | _OPTIONAL_INT_FIELDS, ("an integer", _is_int)),
    **dict.fromkeys(_FLOAT_FIELDS | _OPTIONAL_FLOAT_FIELDS, ("a number", _is_number)),
    **dict.fromkeys(_STRING_FIELDS | _OPTIONAL_STRING_FIELDS, ("a string", _is_string)),
    **dict.fromkeys(_LIST_FIELDS, ("a list of strings", _is_string_list)),
}
_OPTIONAL_FIELDS = _OPTIONAL_INT_FIELDS | _OPTIONAL_FLOAT_FIELDS | _OPTIONAL_STRING_FIELDS


def _field_type_error(field: str, value: object) -> str | None:
    if field in _CHOICE_FIELDS:
        choices = _CHOICE_FIELDS[field]
        if value not in choices:
            return f"must be {' or '.join(map(repr, choices))}, got {value!r}"
        return None
    spec = _FIELD_TYPES.get(field)
    if spec is None:
        return "is not a per-agent framework setting"
    expected, check = spec
    if value is None and field in _OPTIONAL_FIELDS:
        return None
    if not check(value):
        return f"must be {expected}, got {value!r}"
    return None


def _validate_agent_setting_types(updates: Mapping[str, object]) -> None:
    for field, value in updates.items():
        error = _field_type_error(field, value)
        if error is not None:
            raise InvalidConfigOverlay(f"overlay key {field!r} {error}")


def _validate_model_membership(
    value: object, models: Mapping[str, object], *, kind: str = "model"
) -> str | None:
    if isinstance(value, str) and value in models:
        return None
    valid_models = ", ".join(sorted(models))
    return f"value {value!r} is not a registered {kind}; valid {kind}s: {valid_models}"


# meiva:note
# A model without a price can still be spawned and called: the usage path records its tokens and
# zeroes its cost, so the bill silently undercounts instead of failing. Refuse the overlay at the
# door — the alternative is discovering the hole from a daily log line, days later.
# The gate is on the model that will actually run: a withdrawn id declares `unavailable_fallback`
# and the runtime settles it before calling (one hop, as `resolve_available_model` does), so a
# withdrawn id is judged by its fallback. Reading it at the same grain as that settle keeps the
# two from disagreeing.
def _require_priced(
    model: object, models: Mapping[str, object], prices: Collection[str] | None
) -> None:
    if prices is None or not isinstance(model, str) or model in prices:
        return
    fallback = getattr(models.get(model), "unavailable_fallback", None)
    if isinstance(fallback, str) and fallback in prices:
        return
    raise InvalidConfigOverlay(
        f"overlay key 'llm_model' names {model!r}, which has no price in the pricing catalog; "
        "its usage would be recorded with cost 0, so the bill would silently undercount. "
        "Spawn with a priced model, or land the price in the same change that adds the model. "
        "Where: base/lm/pricing/pricing_catalog_archive.json."
    )


def _validate_reasoning_effort_range(value: object) -> str | None:
    from base.api_contracts.harness.model.reasoning_effort import EFFORT_VOCAB

    if value is None:
        return None
    valid_values = ("", *EFFORT_VOCAB)
    if isinstance(value, str) and value in valid_values:
        return None
    rendered_values = ", ".join(repr(candidate) for candidate in valid_values)
    return f"value {value!r} is not valid; valid values: {rendered_values}"


def _validate_bool(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    return f"value {value!r} must be a boolean (true or false)"


def _range_validator(
    *,
    gt: float | None = None,
    ge: float | None = None,
    le: float | None = None,
) -> Callable[[object], str | None]:

    def check(value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value):
            return f"value {value!r} must be a finite number (NaN/Inf rejected)"
        if gt is not None and value <= gt:
            return f"value {value!r} must be greater than {gt}"
        if ge is not None and value < ge:
            return f"value {value!r} must be at least {ge}"
        if le is not None and value > le:
            return f"value {value!r} must be at most {le}"
        return None

    return check


_FRAMEWORK_RANGE_VALIDATORS: dict[str, Callable[[object], str | None]] = {
    "reasoning_effort": _validate_reasoning_effort_range,
    "exec_timeout_seconds": _range_validator(gt=0),
    "llm_stream_inter_chunk_timeout_seconds": _range_validator(gt=0),
    "llm_stream_total_timeout_seconds": _range_validator(gt=0),
    "llm_stream_ttft_timeout_seconds": _range_validator(gt=0),
    "memory_recall_cosine_pregate": _range_validator(ge=0, le=1),
    "memory_recall_deadline_seconds": _range_validator(gt=0),
    "skill_recall_deadline_seconds": _range_validator(gt=0),
    "memory_recall_inject_threshold": _range_validator(ge=0, le=1),
    "auto_compact_fraction": _range_validator(gt=0, le=1),
    "compact_reminder_fraction": _range_validator(gt=0, le=1),
    "skill_recall_threshold": _range_validator(gt=0, le=1),
    "skill_recall_peer_threshold": _range_validator(gt=0, le=1),
    "skill_recall_peer_gate_max_chars": _range_validator(gt=0),
    "skill_recall_peer_gate_deadline_seconds": _range_validator(gt=0),
    "auto_compact_ceiling_tokens": _range_validator(ge=0),
    "claude_thinking_budget_tokens": _range_validator(ge=0),
    "history_dump_keep": _range_validator(ge=0),
    "memory_recall_inject_max": _range_validator(ge=0),
    "skill_recall_max": _range_validator(ge=0),
    "to_user_soft_limit_words": _range_validator(gt=0),
    "fast_acknowledgement": _validate_bool,
}


def _validate_framework_overlay_ranges(
    updates: dict[str, object], *, check_meiva_harness_effort: bool = True
) -> None:
    for field, value in updates.items():
        if not check_meiva_harness_effort and field == "reasoning_effort":
            continue
        validator = _FRAMEWORK_RANGE_VALIDATORS.get(field)
        if validator is None:
            continue
        error = validator(value)
        if error is not None:
            raise InvalidConfigOverlay(f"overlay key {field!r} {error}")


def _validate_overlay_model_shape(overlay: Mapping[str, object]) -> None:
    if "llm_model" not in overlay:
        return
    model = overlay["llm_model"]
    if not isinstance(model, str) or not model.strip():
        raise InvalidConfigOverlay(
            f"overlay key 'llm_model' value {model!r} must be a non-empty model id"
        )


def validate_config_overlay_shape(
    overlay: Mapping[str, object], *, check_meiva_harness_effort: bool = True
) -> None:
    _ = resolve_overlay_targets(overlay)
    _validate_overlay_model_shape(overlay)
    updates = {key: value for key, value in overlay.items() if key != "llm_model"}
    if updates:
        _validate_agent_setting_types(updates)
        _validate_framework_overlay_ranges(
            updates, check_meiva_harness_effort=check_meiva_harness_effort
        )
        timeout = updates.get("exec_timeout_seconds")
        if isinstance(timeout, int | float) and timeout >= 1200.0:
            raise InvalidConfigOverlay(
                "overlay key 'exec_timeout_seconds' must be less than "
                "exec_node_timeout_seconds (1200.0s)"
            )


_DECISION_MODEL_FIELDS = ("skill_recall_model",)


def _validate_decision_model_fields(
    overlay: Mapping[str, object], decision_models: Mapping[str, object] | None
) -> None:
    for field in _DECISION_MODEL_FIELDS:
        if field in overlay:
            if decision_models is None:
                raise InvalidConfigOverlay(
                    f"overlay key {field!r} names a decision model, but the caller supplied "
                    "no decision-model table to check it against"
                )
            error = _validate_model_membership(
                overlay[field], decision_models, kind="decision model"
            )
            if error is not None:
                raise InvalidConfigOverlay(f"overlay key {field!r} {error}")


def validate_config_overlay(
    overlay: Mapping[str, object],
    *,
    models: Mapping[str, object] | None,
    decision_models: Mapping[str, object] | None = None,
    prices: Collection[str] | None = None,
) -> None:
    validate_config_overlay_shape(overlay, check_meiva_harness_effort=(models is not None))
    if "llm_model" in overlay:
        raw_model = overlay["llm_model"]
        if models is not None:
            error = _validate_model_membership(raw_model, models)
            if error is not None:
                raise InvalidConfigOverlay(f"overlay key 'llm_model' {error}")
            _require_priced(raw_model, models, prices)
        elif (
            isinstance(raw_model, str)
            and decision_models is not None
            and raw_model in decision_models
        ):
            raise InvalidConfigOverlay(
                f"overlay key 'llm_model' names decision model {raw_model!r}, "
                "which cannot be used as an agent chat model"
            )
    _validate_decision_model_fields(overlay, decision_models)
