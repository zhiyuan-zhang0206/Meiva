"""The configuration of an Agent on the Meiva Harness, with a program that stands in for it."""

from pathlib import Path

from meiva_meta_harness.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT


def meiva_config(home: Path, executable: Path) -> MeivaHarnessConfig:
    return MeivaHarnessConfig(
        agent=AGENT,
        thread_id=str(AGENT),
        workspace=home,
        user_home=home,
        meiva_home=home,
        host_home=home,
        executable=executable,
        node="mini",
        darwin=False,
        environment={},
        settings=prompt_settings(),
        model="claude-fixture",
    )
