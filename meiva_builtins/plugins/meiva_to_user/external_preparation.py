# meiva:link meiva_builtins/plugins/meiva_to_user/docs/meiva_to_user.md

from pydantic import BaseModel, JsonValue

from base.api_contracts.preparation import HookPayload, HookUpdate, PreparationHook
from base.host.env.agent_slices import Cadence
from base.packages.plugins.extensions import PluginContributions

from ._state import MeivaToUserState
from .preparation import panel_update


class PanelObservation(BaseModel):
    words: int | None
    limit: int
    cadence: Cadence


def prepare_reminder(payload: HookPayload, compact_version: int, facts: HookPayload) -> HookUpdate:
    state = MeivaToUserState.model_validate(payload)
    observed_version = facts.get("panel_version")
    new_write = isinstance(observed_version, str) and observed_version != payload.get(
        "panel_version"
    )
    if not state.panel_written and not new_write:
        return HookUpdate()
    observation = PanelObservation.model_validate(facts)
    updated, note = panel_update(
        state,
        compact_version,
        words=observation.words,
        limit=observation.limit,
        cadence=observation.cadence,
    )
    reminded = list[JsonValue](sorted(updated.reminded))
    return HookUpdate(
        payload={
            "panel_written": updated.panel_written,
            "last_seen_compact": updated.last_seen_compact,
            "reminded": reminded,
            **({"panel_version": observed_version} if isinstance(observed_version, str) else {}),
        },
        note=note,
    )


def contribute() -> PluginContributions:
    return PluginContributions(preparation=(PreparationHook("panel_limit", 1, prepare_reminder),))
