from __future__ import annotations

import os
from pathlib import Path

from base.host.env.agent_slices import AgentSlices
from meiva_meta_harness.agent_host.invocation.provider.prompt_settings import PromptSettings


def prompt_settings(credentials_file: Path | None = None, **pins: object) -> PromptSettings:
    """Default composer settings with `pins` applied; without a credentials file Recall is off."""
    return PromptSettings(
        AgentSlices.resolve({"llm_model": "fixture", **pins}), credentials_file, os.geteuid()
    )
