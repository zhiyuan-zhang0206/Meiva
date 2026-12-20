# meiva:note
# The ambient environment reader for composition roots.

from __future__ import annotations

import os


def test_process_environment_is_the_live_process_environment() -> None:
    from meiva_meta_harness.host.env.registry import process_environment

    assert process_environment() is os.environ
