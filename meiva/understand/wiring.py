# meiva:note
# Build the `UnderstandDeps` of this process: its models and knobs (module constants: tunables
# with no operator story), the model catalog, the bound agent's workspace and output site.
# `understand_deps_for` takes the process facts as values; `understand_deps` reads them once from
# this process's SDK installation.

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from base.agents.context import MeivaContext
from base.host.env.agent_slices import ModelOverrides
from base.lm.catalog import ModelCatalog
from base.lm.catalog.provider_keys import ProviderKeys
from meiva import files
from meiva.sdk_surface import agent_identity, process_context
from meiva.sdk_surface import settings as sdk_settings
from meiva.understand.answer import OVERFLOW_DIRNAME, OutputSite, RetryPolicy, UnderstandDeps
from meiva.understand.routing import UnderstandModels

__all__ = ["understand_deps", "understand_deps_for"]

MODELS = UnderstandModels(
    text="deepseek-flash",
    image="deepseek-flash",
    pdf="gemini-3.8-flash",
    audio="gemini-3.8-flash",
    video="gemini-3.8-flash",
)
MEDIA_RESOLUTION = "high"
MEDIA_THINKING_LEVEL = "medium"
TIMEOUT_S = 60.0
RETRY = RetryPolicy(attempts=1, delay_seconds=2.0, max_delay_seconds=30.0)


# meiva:note
# The bound agent's `.exec_output/` site, under the Meiva home `context` carries, or None outside
# an agent process.
def _output_site(context: MeivaContext) -> OutputSite | None:
    try:
        agent_id = agent_identity.require_agent_id(context)
    except RuntimeError:
        return None
    return OutputSite(
        files.agent_workspace(agent_id) / OVERFLOW_DIRNAME,
        context.require_clock(),
    )


# meiva:note
# The deps for one `meiva.understand` call, read from this process's SDK installation.
def understand_deps() -> UnderstandDeps:
    context = process_context.current_context()
    if process_context.in_exec_turn():
        from meiva.files import cwd as _cwd

        base_dir = _cwd.get()
    else:
        base_dir = files.workspace_base_for(context)
    return understand_deps_for(
        catalog=sdk_settings.model_catalog(),
        keys=sdk_settings.provider_keys(),
        overrides=sdk_settings.model_overrides(),
        base_dir=base_dir,
        output=_output_site(context),
        now=sdk_settings.clock().now,
        rng=context.require_rng(),
    )


def understand_deps_for(
    *,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    overrides: ModelOverrides,
    base_dir: Path,
    output: OutputSite | None,
    now: Callable[[], datetime],
    rng: random.Random,
) -> UnderstandDeps:
    return UnderstandDeps(
        catalog=catalog,
        keys=keys,
        overrides=overrides,
        models=MODELS,
        media_resolution=MEDIA_RESOLUTION,
        media_thinking_level=MEDIA_THINKING_LEVEL,
        media_base_url=None,
        llm_override="",
        timeout_seconds=TIMEOUT_S,
        retry=RETRY,
        base_dir=base_dir,
        output=output,
        now=now,
        rng=rng,
    )
