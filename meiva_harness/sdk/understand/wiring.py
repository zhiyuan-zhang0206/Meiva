# meiva:note
# Build the `UnderstandDeps` of this process: its models and knobs (module constants: tunables
# with no user story), the model catalog, the bound agent's workspace and output site.
# `understand_deps_for` takes the process facts as values; `understand_deps` reads them once from
# this process's SDK installation.

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from base.host.env.agent_slices import ModelOverrides
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.sdk.understand.answer import OutputSite, RetryPolicy, UnderstandDeps
from meiva_harness.sdk.understand.routing import UnderstandModels

__all__ = ["understand_deps_for"]

MODELS = UnderstandModels(
    text="deepseek-flash",
    image="deepseek-flash",
    pdf="gemini-3.8-flash",
    audio="gemini-3.8-flash",
    video="gemini-3.8-flash",
)
# The effort of each content type when the caller names none.
EFFORTS = {"text": "max", "image": "max", "pdf": "medium", "audio": "medium", "video": "medium"}
MEDIA_RESOLUTION = "high"
TIMEOUT_S = 60.0
RETRY = RetryPolicy(attempts=1, delay_seconds=2.0, max_delay_seconds=30.0)


# meiva:note
# The bound agent's `.exec_output/` site, under the Meiva home `context` carries, or None outside
# an agent process.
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
        efforts=EFFORTS,
        media_resolution=MEDIA_RESOLUTION,
        media_base_url=None,
        llm_override="",
        timeout_seconds=TIMEOUT_S,
        retry=RETRY,
        base_dir=base_dir,
        output=output,
        now=now,
        rng=rng,
    )
