# meiva:note
# One manifest entry, one row: create a missing declarative row with the
# manifest's `default_enabled`, resync code and trigger policy, and preserve an
# existing row's operator-owned enabled state and description.
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from base.clock.recurring import RecurringTrigger, RecurringTriggerKind
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.paths import repo_root

# The manifest ships in the repo checkout every deployed unit runs from
# ($MEIVA_HOME/source on prod), so repo_root() resolves it in prod and in dev
# worktrees alike.
MANIFEST_PATH = repo_root() / "schedules" / "manifest.json"

# The two manifest classes — product (default enabled) and operator (default
# disabled). Unknown classes fail fast rather than guessing a default.
_BUILTIN_CLASSES = frozenset({"product", "operator"})
_BUILTIN_PLACEMENTS = frozenset({"gateway", "per_machine"})


class ManifestError(ValueError):
    """The built-in schedules manifest is malformed — missing fields, an
    unknown class, or a script file that does not sit beside the manifest."""


@dataclass(frozen=True)
class BuiltinSchedule:
    """One manifest entry — a schedule that ships with Meiva."""

    name: str
    klass: str  # "product" | "operator"
    default_enabled: bool
    description: str
    script: str
    command: str
    placement: str = "gateway"
    trigger_kind: RecurringTriggerKind = "cron"
    cron_expr: str | None = None
    interval_seconds: int | None = None
    timezone: str | None = None
    timeout_seconds: int = 600


def _manifest_name(entry: dict[str, object]) -> str:
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        raise ManifestError(f"malformed manifest entry: {entry!r} — missing 'name'")
    return name


def _manifest_string(entry: dict[str, object], name: str, field_name: str, default: str) -> str:
    value = entry.get(field_name, default)
    if not isinstance(value, str):
        raise ManifestError(f"manifest schedule {name!r}: {field_name!r} must be a string")
    return value


def _optional_manifest_string(entry: dict[str, object], name: str, field_name: str) -> str | None:
    value = entry.get(field_name)
    if value is not None and not isinstance(value, str):
        raise ManifestError(f"manifest schedule {name!r}: {field_name} must be a string")
    return value


def _manifest_trigger(entry: dict[str, object], name: str) -> RecurringTrigger:
    trigger_kind = entry.get("trigger_kind")
    if trigger_kind not in ("cron", "every"):
        raise ManifestError(f"manifest schedule {name!r}: trigger_kind must be 'cron' or 'every'")
    interval_seconds = entry.get("interval_seconds")
    if interval_seconds is not None and not isinstance(interval_seconds, int):
        raise ManifestError(f"manifest schedule {name!r}: interval_seconds must be an integer")
    timeout_seconds = entry.get("timeout_seconds", 600)
    if not isinstance(timeout_seconds, int):
        raise ManifestError(f"manifest schedule {name!r}: timeout_seconds must be an integer")
    trigger = RecurringTrigger(
        kind=trigger_kind,
        cron_expr=_optional_manifest_string(entry, name, "cron_expr"),
        interval_seconds=interval_seconds,
        timezone=_optional_manifest_string(entry, name, "timezone"),
        timeout_seconds=timeout_seconds,
    )
    try:
        trigger.validate()
    except ValueError as exc:
        raise ManifestError(f"manifest schedule {name!r}: {exc}") from exc
    return trigger


def _manifest_class(entry: dict[str, object], name: str) -> str:
    klass = entry.get("class")
    if not isinstance(klass, str) or klass not in _BUILTIN_CLASSES:
        raise ManifestError(
            f"manifest schedule {name!r}: unknown class {klass!r} (expected {sorted(_BUILTIN_CLASSES)})"
        )
    return klass


def _manifest_placement(entry: dict[str, object], name: str) -> str:
    placement = entry.get("placement", "gateway")
    if not isinstance(placement, str) or placement not in _BUILTIN_PLACEMENTS:
        raise ManifestError(
            f"manifest schedule {name!r}: unknown placement {placement!r} "
            f"(expected {sorted(_BUILTIN_PLACEMENTS)})"
        )
    return placement


def _manifest_enabled(entry: dict[str, object], name: str) -> bool:
    enabled = entry.get("default_enabled")
    if not isinstance(enabled, bool):
        raise ManifestError(f"manifest schedule {name!r}: 'default_enabled' must be a bool")
    return enabled


def _parse_manifest_entry(item: object, manifest_dir: Path) -> BuiltinSchedule:
    if not is_object_dict(item):
        raise ManifestError(f"malformed manifest entry: {item!r} — expected an object")
    entry = item
    name = _manifest_name(entry)
    script = _manifest_string(entry, name, "script", "")
    command = _manifest_string(entry, name, "command", "")
    if not script or not command:
        raise ManifestError(f"manifest schedule {name!r}: 'script' and 'command' are required")
    trigger = _manifest_trigger(entry, name)
    script_file = manifest_dir / script
    if not script_file.is_file():
        raise ManifestError(f"manifest schedule {name!r}: script file {script_file} does not exist")
    return BuiltinSchedule(
        name=name,
        klass=_manifest_class(entry, name),
        default_enabled=_manifest_enabled(entry, name),
        description=_manifest_string(entry, name, "description", ""),
        script=script,
        command=command,
        placement=_manifest_placement(entry, name),
        trigger_kind=trigger.kind,
        cron_expr=trigger.cron_expr,
        interval_seconds=trigger.interval_seconds,
        timezone=trigger.timezone,
        timeout_seconds=trigger.timeout_seconds,
    )


def load_manifest(path: Path | None = None) -> list[BuiltinSchedule]:
    """Parse and validate the built-in schedules manifest.

    Raises:
        FileNotFoundError: no manifest at ``path`` (or the default).
        ManifestError: malformed manifest — missing fields, unknown class, or
            a script file that does not sit beside the manifest.
    """
    manifest_path = path or MANIFEST_PATH
    with manifest_path.open() as f:
        payload = object_of(json.load, f)
    if not is_object_dict(payload):
        raise ManifestError(f"malformed manifest {manifest_path}: expected a JSON object")
    entries_raw = payload.get("builtin_schedules")
    if not is_object_list(entries_raw):
        raise ManifestError(
            f"malformed manifest {manifest_path}: expected {{builtin_schedules: [...]}}"
        )
    return [_parse_manifest_entry(item, manifest_path.parent) for item in entries_raw]


def template_for_schedule_name(
    name: str, manifest: Sequence[BuiltinSchedule]
) -> BuiltinSchedule | None:
    for entry in manifest:
        if entry.placement == "gateway" and entry.name == name:
            return entry
        if entry.placement == "per_machine":
            prefix = f"{entry.name}:"
            if name.startswith(prefix) and len(name) > len(prefix):
                return entry
    return None
