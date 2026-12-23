"""What a scan of Meiva Harness records says of inputs whose outcome it cannot tell."""

import sys
from pathlib import Path

from base.api_contracts.harness.arp.jsonl import RECORD_BATCH_LIMIT
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from meiva_meta_harness.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

from ..host_fixture import fixture_host

# Answers as `meiva-harness --records`: it cannot read a batch with the key `broken`, and the turn
# of the key `killed` has no final checkpoint.
_HARNESS = """#!{python}
import json, sys
request = json.loads(sys.stdin.buffer.readline())
keys = request["input_keys"]
if "broken" in keys:
    sys.exit("damaged checkpoint")
print(json.dumps({{
    "version": 3, "type": "record_batch", "agent": request["agent"],
    "thread_id": request["thread_id"], "turns": [], "calls": [],
    "consumed_without_final": [key for key in keys if key == "killed"],
    "missing_input_keys": [key for key in keys if key != "killed"], "missing_turn_refs": [],
}}))
"""


def test_a_scan_names_the_inputs_it_cannot_tell_the_outcome_of(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    executable = home / "meiva-harness"
    _ = executable.write_text(_HARNESS.format(python=sys.executable), encoding="utf-8")
    executable.chmod(0o755)
    config = MeivaHarnessConfig(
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
    writes, clock = fixture_host(home), system_clock()
    sessions = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=clock, input_context=input_context(writes, clock)
    )
    first = ("killed", *(f"unread-{n}" for n in range(RECORD_BATCH_LIMIT - 1)))
    second = ("broken", "beside-it")

    scan = sessions.scan_record(AGENT, (*first, *second))
    assert scan.unfinished == ("killed",)
    [gap] = scan.gaps
    assert gap.input_keys == second and "damaged checkpoint" in gap.detail

    live = sessions.scan_record(AGENT, first, writer_alive=True)
    assert live.unfinished == () and live.gaps == ()
