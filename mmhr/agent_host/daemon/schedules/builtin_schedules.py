# meiva:note
# The built-in schedules a release ships: `schedules/manifest.json`, parsed strictly. Each host
# reconciles them into its own `host.db` (`host_schedules.builtins`): a missing one is created
# disabled in the host's system zone, and a user enables it where it should run.
# meiva:link docs/decisions/agents/scheduling/2026-12-18-host-schedule-engine.md
from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from base.api_contracts.host.capabilities.schedule_capability import ScheduleTimeout
from base.clock.recurring import RecurringTrigger, RecurringTriggerKind
from base.paths import repo_root

# The manifest ships in the repo checkout every deployed unit runs from
# ($MEIVA_HOME/source on prod), so repo_root() resolves it in prod and in dev
# worktrees alike.
MANIFEST_PATH = repo_root() / "schedules" / "manifest.json"


class ManifestError(ValueError):
    """The built-in schedules manifest is malformed: an unknown or missing field, an invalid
    trigger, a repeated name, or a script file that does not sit beside the manifest."""


class BuiltinSchedule(BaseModel):
    """One manifest entry: a script schedule that ships with Meiva."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=64)]
    description: Annotated[str, Field(min_length=1)]
    # A path relative to the manifest's directory.
    script: Annotated[str, Field(min_length=1)]
    trigger_kind: RecurringTriggerKind
    cron_expr: str | None = None
    interval_seconds: int | None = None
    timeout_seconds: ScheduleTimeout = 600

    @model_validator(mode="after")
    def _trigger(self) -> Self:
        RecurringTrigger(
            kind=self.trigger_kind,
            cron_expr=self.cron_expr,
            interval_seconds=self.interval_seconds,
        ).validate()
        return self


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Literal[2]
    builtin_schedules: tuple[BuiltinSchedule, ...]

    @model_validator(mode="after")
    def _unique(self) -> Self:
        names = [entry.name for entry in self.builtin_schedules]
        if len(names) != len(set(names)):
            raise ValueError("built-in schedule names repeat")
        return self


def load_manifest(path: Path | None = None) -> tuple[BuiltinSchedule, ...]:
    """Parse and validate the built-in schedules manifest.

    Raises:
        FileNotFoundError: no manifest at ``path`` (or the default).
        ManifestError: the manifest is malformed.
    """
    manifest_path = path or MANIFEST_PATH
    try:
        manifest = _Manifest.model_validate_json(manifest_path.read_bytes())
    except ValidationError as exc:
        raise ManifestError(f"malformed manifest {manifest_path}: {exc}") from exc
    root = manifest_path.parent.resolve()
    for entry in manifest.builtin_schedules:
        script = (root / entry.script).resolve()
        if not script.is_relative_to(root) or not script.is_file():
            raise ManifestError(
                f"manifest schedule {entry.name!r}: script file {script} does not exist"
            )
    return manifest.builtin_schedules
