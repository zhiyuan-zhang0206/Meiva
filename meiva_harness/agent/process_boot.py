from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    # meiva:note
    # Annotation-only: this module is on the exec child's start path
    # (`meiva_harness/agent/tests/execution/test_lazy_child_imports.py` probes that importing
    # it leaves the LM stack unloaded), while `boot_agent_scope`'s answer is the
    # caller's `AgentRuntime.llm`. The model itself is built by
    # `meiva_harness.lm.factory` at the call site. Registered in
    # `[type-checking.files]`.
    from langchain_core.language_models import BaseChatModel

from base.api_contracts.agent_contract import (
    DEFAULT_HARNESS,
    Harness,
    HarnessAdapterKind,
    harness_adapter_facts,
)
from base.host.env.agent_slices import ModelOverrides, agent_setting
from base.lm.provider_keys import ProviderKeys
from base.paths import workspace_dir
from meiva.sdk_surface import sdk_disable
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.catalog.provider_contract import ProviderBinding


# meiva:note
# The tuple twin of `base.host.boundary.json_values.is_object_list`: the registry hands a list
# setting back as a tuple (`agent_slices._value`), and a TypeGuard is what turns `object` into a
# sequence of `object` instead of a sequence of `Unknown`.
def _is_sequence(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, list | tuple)


# meiva:note
# A per-agent setting the config registry declares as a list of names. `agent_setting` answers
# `object` (its reader is the SDK config authority), so a value of another shape stops the boot
# naming the setting instead of iterating a string into single characters.
def _names(value: object, setting: str) -> list[str]:
    if not _is_sequence(value):
        raise TypeError(f"{setting} must be a list of names, got {type(value).__name__}")
    names = [item for item in value if isinstance(item, str)]
    if len(names) != len(value):
        raise TypeError(f"{setting} must hold only names")
    return names


def apply_per_agent_sdk_disable(*, default_reader: Callable[[str, str], object]) -> None:
    configured = agent_setting("sdk_disable", default_reader=default_reader)
    sdk_disable.apply_sdk_disable(_names(configured, "sdk_disable"))


async def boot_agent_scope(
    agent_id: int,
    llm_model: str,
    overrides: ModelOverrides,
    *,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    llm_override: str,
    home: Path,
    harness: Harness = DEFAULT_HARNESS,
) -> tuple[BaseChatModel | None, ProviderBinding | None]:
    workspace = workspace_dir(agent_id, home=home)

    from meiva.support.to_user.document import ensure_document

    ensure_document(workspace)

    from meiva.ui import ask

    from .preparation.desktop_permissions import notify_desktop_permissions_at_startup

    await notify_desktop_permissions_at_startup(home, ask=ask)

    if harness_adapter_facts(harness).kind is HarnessAdapterKind.EXTERNAL_CLI:
        return None, None

    from meiva_harness.lm.factory import build_chat_model_bound

    return build_chat_model_bound(
        llm_model,
        agent_id=agent_id,
        overrides=overrides,
        meter=False,
        catalog=catalog,
        keys=keys,
        llm_override=llm_override,
    )
