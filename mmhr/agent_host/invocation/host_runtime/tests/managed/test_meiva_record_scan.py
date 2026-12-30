"""What a scan of Meiva Harness records says of inputs whose outcome it cannot tell."""

import sys
from pathlib import Path

from base.api_contracts.harness.arp.jsonl import RECORD_BATCH_LIMIT
from base.clock.tests.fakes import system_clock
from base.lm.pricing.archive import load_price_book
from mmhr.agent_host.invocation.composer.tests.input_contexts import input_context
from mmhr.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_driver import HostDrivers
from mmhr.agent_host.invocation.host_runtime.tests.meiva_config_fixture import (
    meiva_config,
)
from mmhr.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from mmhr.domain.peer_contract.tests.ids import AGENT

from ..host_fixture import fixture_host
from .runtime_fixture import on_meiva

# Answers as `meiva-harness --records`: the checkpoint of the key `broken` is damaged, the turn of the
# key `killed` has no final checkpoint, and a request with the key `no-database` fails.
_HARNESS = """#!{python}
import json, sys
request = json.loads(sys.stdin.buffer.readline())
keys = request["input_keys"]
if "no-database" in keys:
    sys.exit("unreadable database")
broken = [key for key in keys if key == "broken"]
seq = request.get("after_seq")
calls = [] if seq is None else [{{
    "call_id": f"compact-{{seq}}",
    "inbox_id": None,
    "occurred_at": "2026-01-01T00:00:00Z",
    "model": "claude-fixture",
    "tokens_in": 10,
    "tokens_out": 2,
    "tokens_reasoning": 0,
    "cache_read": None,
    "cache_write_5m": 0,
    "cache_write_30m": 0,
    "cache_write_1h": 0,
    "cost_usd": 0.5,
}}]
print(json.dumps({{
    "version": 3, "type": "record_batch", "agent": request["agent"],
    "thread_id": request["thread_id"], "turns": [], "calls": calls,
    "unreadable_calls": None, "next_seq": 1 if seq == 0 else None,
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
    executable = _record_cli(home)
    config = meiva_config(home, executable)
    writes, clock = fixture_host(home), system_clock()
    sessions = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=clock, input_context=input_context(writes, clock)
    )
    first = ("killed", "broken", *(f"unread-{n}" for n in range(RECORD_BATCH_LIMIT - 2)))
    second = ("no-database", "beside-it")

    scan = sessions.scan_record(AGENT, (*first, *second))
    assert scan.unfinished == ("killed",)
    damaged, unread = scan.gaps
    assert damaged.input_keys == ("broken",) and "damaged checkpoint" in damaged.detail
    assert unread.input_keys is None and "unreadable database" in unread.detail

    live = sessions.scan_record(AGENT, first, writer_alive=True)
    assert live.unfinished == () and [gap.input_keys for gap in live.gaps] == [("broken",)]


def _record_cli(home: Path) -> Path:
    executable = home / "meiva-harness"
    _ = executable.write_text(_HARNESS.format(python=sys.executable), encoding="utf-8")
    executable.chmod(0o755)
    return executable


async def test_clean_host_startup_books_both_pages_of_inputless_calls_once(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    config = meiva_config(home, _record_cli(home))
    agent = on_meiva(home)
    for _ in range(2):
        runtime = agent.boot()
        sessions = MeivaHarnessSessions(
            lambda _agent: config,
            agent.writes,
            clock=runtime.clock,
            input_context=input_context(agent.writes, runtime.clock),
        )
        driver = HostDrivers(
            agent.writes,
            runtime,
            sessions,
            RecordedCallBooks(agent.writes, load_price_book()),
            lambda _agent, _harness: None,
        )
        assert await driver.startup(AGENT) == frozenset()
    with agent.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert conn.execute(
            "SELECT call_id, turn_inbox_id, tokens_in, tokens_out, cost_usd "
            "FROM host_llm_usage_ledger ORDER BY call_id"
        ).fetchall() == [("compact-0", 0, 10, 2, 0.5), ("compact-1", 0, 10, 2, 0.5)]
