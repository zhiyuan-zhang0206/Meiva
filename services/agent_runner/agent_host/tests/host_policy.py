import os
import random
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from base.agents.messages.timestamp_policy import TimestampSource
from base.clock import Clock
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import settings
from base.config.tests.configuration import defaults, snapshot_process_config
from base.lm.harness.registration import SecureRandom
from base.native_process.stop_timing import CANCEL_UNWIND_TIMEOUT_S
from base.packages.plugin_providers import build_model_catalog
from base.packages.tests.model_catalog import inert_keys
from base.paths import meiva_home
from services.agent_runner.agent_host.runtime import (
    HostCachePolicy,
    HostPolicy,
    PersonalDreamPolicy,
    StallTiming,
    WorkspaceHygienePolicy,
)


# meiva:note
# A host policy with this process's settings as its values, the way the root reads them once;
# `changes` name the fields a test gives other values.
def configured_policy(**changes: Any) -> HostPolicy:
    daemon = settings.daemon
    return replace(
        HostPolicy(
            max_concurrent_turns=daemon.host_max_concurrent_turns,
            provider_keys=inert_keys(build_model_catalog(home=meiva_home())),
            cache=HostCachePolicy(
                idle_ttl_seconds=daemon.host_agent_idle_ttl_seconds,
                external_harness_idle_ttl_seconds=daemon.host_external_harness_idle_ttl_seconds,
                size=daemon.host_agent_cache_size,
            ),
            default_model=settings.lm.llm_model,
            llm_override=settings.lm.llm_override,
            default_reader=defaults(),
            clock_factory=Clock.from_settings,
            harness_registration_ttl_seconds=daemon.harness_registration_ttl_seconds,
            harness_environ={"HOME": "/nonexistent/host-policy-home"},
            environ=dict(os.environ),
            # meiva:note
            # The host's generator draws credentials, so it is a SystemRandom in a test too.
            rng=SecureRandom(random.SystemRandom()),
            pid=os.getpid(),
            user_home=Path("/nonexistent/host-policy-user-home"),
            python=Path(sys.executable),
            stall=StallTiming(
                scan_interval_s=daemon.host_turn_progress_scan_interval_seconds,
                no_progress_timeout_s=daemon.host_turn_no_progress_timeout_seconds,
                unwind_timeout_s=CANCEL_UNWIND_TIMEOUT_S,
            ),
            workspace_hygiene=WorkspaceHygienePolicy(
                enabled=daemon.workspace_hygiene_enabled,
                max_items_per_dir=daemon.workspace_hygiene_max_items_per_dir,
                remind_cooldown_seconds=daemon.workspace_hygiene_remind_cooldown_seconds,
            ),
            personal_dream=PersonalDreamPolicy(
                enabled=daemon.personal_dream_enabled,
                cooldown_seconds=daemon.personal_dream_cooldown_seconds,
                index_max_lines=daemon.personal_dream_index_max_lines,
                max_files=daemon.personal_dream_max_files,
            ),
        ),
        **changes,
    )


def configured_machine(*, name: str | None = None) -> ConfiguredMachineIdentity:
    machine = ConfiguredMachineIdentity(snapshot_process_config())
    if name is not None:
        machine.set(name=name)
    return machine


def assert_sdk_context(expected: object | None, *, bound: bool) -> None:
    import meiva

    assert getattr(meiva, "context", None) is expected
    assert hasattr(meiva, "context") is bound


# meiva:note
# The test composition root supplies the host's independent clock resource explicitly.
def handoff_timestamps() -> TimestampSource:
    return TimestampSource(
        clock=Clock.from_settings(), timestamps_enabled=settings.general.message_timestamps
    )
