"""The live environment reader for composition roots."""

from __future__ import annotations

import os
from collections.abc import Mapping


# meiva:note
# Composition roots read the live environment and pass it down as a value. A caller that needs
# a modified environment for a child copies it first (`dict(process_environment())`).
# meiva:link meiva_meta_harness/host/env/docs/registry.md
def process_environment() -> Mapping[str, str]:
    return os.environ
