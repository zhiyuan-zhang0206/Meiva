"""Dependencies for web reads that use a model."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from base.host.env.agent_slices import ModelOverrides
from base.lm.provider_keys import ProviderKeys
from meiva.web.configs import DeepSeekFetchConfig, JinaConfig
from meiva.web.deps import ReaderProvider
from meiva_harness.lm.catalog import ModelCatalog


@dataclass(frozen=True)
class FetchModel:
    model: str
    reasoning: str
    retry_attempts: int
    retry_delay_seconds: float
    retry_max_delay_seconds: float
    timeout_seconds: float
    llm_override: str
    catalog: ModelCatalog
    keys: ProviderKeys
    overrides: ModelOverrides
    now: Callable[[], datetime]


@dataclass(frozen=True)
class FetchDeps:
    reader: ReaderProvider
    jina: JinaConfig
    deepseek: DeepSeekFetchConfig
    fetch_model: FetchModel
    # meiva:note
    # The process generator, as in `SearchDeps`: both deps bundles hand it to `send_json`.
    rng: random.Random = field(compare=False, repr=False)
