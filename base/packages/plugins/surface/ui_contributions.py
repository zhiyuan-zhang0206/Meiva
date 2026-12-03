# meiva:link future/frontend-plugin-contributions.md
# meiva:note
# `contributions.ui` — the declarative status-card schema (`stats` and `statsFace`).
# A status card is a declaration (identity and label); its value is runtime data
# the plugin writes through `base/packages/plugins/surface/stats.py`, never part
# of the manifest.

from __future__ import annotations

import re

from base.host.boundary.json_values import is_object_dict, is_object_list

# Contribution types supported under `contributions.ui`.
UI_KEYS = ("stats", "statsFace")

# meiva:note
# A status card id. The strict spelling matters because the id is the
# `(plugin, id)` key of the plugin's value row in `plugin_stats`, so a card
# whose id a writer cannot reproduce renders as a permanently empty card
# instead of an error.
# meiva:link future/frontend-plugin-contributions.md
_STAT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

_STATS_FACE_RE = re.compile(r"^[A-Za-z0-9._~-]+\.py$")


def _entry_fields(
    entry: object,
    what: str,
    required: tuple[str, ...],
    errors: list[str],
    optional: tuple[str, ...] = (),
) -> dict[str, object] | None:
    """The entry as a dict once it is an object with exactly the known fields.

    None when it is not usable at all (the caller skips it); missing/unknown
    fields are reported here so one bad entry yields one readable report.
    """
    known = required + optional
    if not is_object_dict(entry):
        errors.append(f"{what}: expected an object with {', '.join(required)}")
        return None
    data = entry
    for field in data:
        if field not in known:
            errors.append(f"{what}: unknown field {field!r} (one of {', '.join(known)})")
    for field in required:
        if field not in data:
            errors.append(f"{what}: missing required field {field!r}")
            return None
    return data


def _non_empty_str(value: object, what: str, errors: list[str]) -> str | None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{what}: expected a non-empty string; got {value!r}")
        return None
    return value


# meiva:note
# `stats` — cards the status panel renders, in declaration order.
# A card is identity + label only. The card's value is not declared here:
# it is runtime data keyed by `(plugin, id)` in `plugin_stats`, written by
# the plugin's own code and joined into the panel by the console. A card
# with no value row renders as an explicit empty state, which is what makes
# the declaration the right place for the card's existence — a machine with
# the plugin installed but no credentials shows the card, not nothing.
# meiva:link future/frontend-plugin-contributions.md
def _validate_stats(value: object, errors: list[str]) -> list[dict[str, object]]:
    if not is_object_list(value):
        errors.append("contributions.ui.stats: expected a list of status cards")
        return []
    cards: list[dict[str, object]] = []
    seen: set[str] = set()
    for i, entry in enumerate(value):
        what = f"contributions.ui.stats[{i}]"
        data = _entry_fields(entry, what, ("id", "label"), errors)
        if data is None:
            continue
        raw_id = data["id"]
        if not isinstance(raw_id, str) or _STAT_ID_RE.match(raw_id) is None:
            errors.append(
                f"{what}.id: {raw_id!r} must match {_STAT_ID_RE.pattern} "
                "(it keys the plugin's value row in plugin_stats)"
            )
            continue
        if raw_id in seen:
            errors.append(f"{what}.id: duplicate status card {raw_id!r}")
            continue
        label = _non_empty_str(data["label"], f"{what}.label", errors)
        if label is None:
            continue
        seen.add(raw_id)
        cards.append({"id": raw_id, "label": label})
    return cards


def validate_ui_contributions(value: object, errors: list[str]) -> dict[str, object]:
    """Validate `contributions.ui`, appending every problem found to `errors`.

    Returns the normalized declaration — the same JSON shape with entries that
    validated, so a caller can consume it without re-reading the manifest. The
    manifest validator raises on a non-empty `errors`, so a partially parsed
    return is never handed to a consumer.
    """
    if not is_object_dict(value):
        errors.append(f"contributions.ui must be an object with {'/'.join(UI_KEYS)}")
        return {}
    parsed: dict[str, object] = {}
    for key, raw in value.items():
        if key not in UI_KEYS:
            errors.append(
                f"contributions.ui: unknown contribution type {key!r} (one of {', '.join(UI_KEYS)})"
            )
            continue
        if key == "stats":
            parsed[key] = _validate_stats(raw, errors)
        elif (
            not isinstance(raw, str)
            or raw.startswith(".")
            or "/" in raw
            or not _STATS_FACE_RE.match(raw)
        ):
            errors.append(
                "contributions.ui.statsFace must be a relative Python filename matching ^[A-Za-z0-9._~-]+\\.py$"
            )
        else:
            parsed[key] = raw
    return parsed
