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

# Answers as `meiva-harness --records`: the checkpoint of the key `broken` is damaged, the turn of the
# key `killed` has no final checkpoint, and a request with the key `no-database` fails.
_HARNESS = """#!{python}
import json, sys
request = json.loads(sys.stdin.buffer.readline())
keys = request["input_keys"]
if "no-database" in keys:
    sys.exit("unreadable database")
broken = [key for key in keys if key == "broken"]
print(json.dumps({{
    "version": 3, "type": "record_batch", "agent": request["agent"],
    "thread_id": request["thread_id"], "turns": [], "calls": [],
    "unreadable_calls": "damaged rows: 1" if broken else None,
    "consumed_without_final": [key for key in keys if key == "killed"],
    "unreadable": [
        {{"checkpoint_id": "7", "input_keys": broken, "detail": "damaged checkpoint"}}
    ] if broken else [],
    "missing_input_keys": [key for key in keys if key not in ("killed", "broken")],
    "missing_turn_refs": [],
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
    first = ("killed", "broken", *(f"unread-{n}" for n in range(RECORD_BATCH_LIMIT - 2)))
    second = ("no-database", "beside-it")

    scan = sessions.scan_record(AGENT, (*first, *second))
    assert scan.unfinished == ("killed",)
    damaged, usage, unread = scan.gaps
    assert damaged.input_keys == ("broken",) and "damaged checkpoint" in damaged.detail
    assert usage.input_keys == () and "damaged rows: 1" in usage.detail
    assert unread.input_keys is None and "unreadable database" in unread.detail

    live = sessions.scan_record(AGENT, first, writer_alive=True)
    assert live.unfinished == () and [gap.input_keys for gap in live.gaps] == [("broken",), ()]
