"""What a scan of Meiva Harness records says of inputs whose outcome it cannot tell."""

import asyncio
import sys
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.harness.arp.events import (
    SessionStarted,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
    Usage,
)
from base.api_contracts.harness.arp.jsonl import (
    RECORD_BATCH_LIMIT,
    CommittedInput,
    CommittedTurn,
    TurnRef,
    dump_event,
    input_uuid,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.pricing.archive import load_price_book
from base.packages.skills.indexing import converge_skills
from mmhr.agent_host.invocation.composer.tests.input_contexts import input_context
from mmhr.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from mmhr.agent_host.invocation.external.meiva_harness_records import checkpoint_database
from mmhr.agent_host.invocation.host_local import inbound_received_at
from mmhr.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    HarnessTransition,
    StoredRuntimePin,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.serve.delivery_build import build_host_drivers
from mmhr.agent_host.invocation.host_runtime.tests.meiva_config_fixture import (
    meiva_config,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from mmhr.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from mmhr.agent_host.invocation.settlement.projection_store import read_projected_turn_for_inbox
from mmhr.domain.peer_contract.tests.ids import AGENT

from ..host_fixture import fixture_host, submit_chat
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

    assert not scan.verified_absent
    database = checkpoint_database(config.meiva_home, AGENT)
    database.parent.mkdir(parents=True)
    database.touch()
    assert sessions.scan_record(AGENT, first).verified_absent == frozenset(first[2:])

    live = sessions.scan_record(AGENT, first, writer_alive=True)
    assert live.unfinished == () and [gap.input_keys for gap in live.gaps] == [("broken",)]
    assert not live.verified_absent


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
        driver = build_host_drivers(
            agent.writes,
            runtime,
            sessions,
            RecordedCallBooks(agent.writes, load_price_book()),
        )
        assert await driver.startup(AGENT) == frozenset()
    with agent.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert conn.execute(
            "SELECT call_id, turn_inbox_id, tokens_in, tokens_out, cost_usd "
            "FROM host_llm_usage_ledger ORDER BY call_id"
        ).fetchall() == [("compact-0", 0, 10, 2, 0.5), ("compact-1", 0, 10, 2, 0.5)]


_NATIVE_SESSION = r"""
if sys.argv[1] == "session":
    sys.stdout.buffer.write({ready!r})
    sys.stdout.buffer.flush()
    offered = 0
    for line in sys.stdin:
        command = json.loads(line)["command"]
        with open("native-commands", "a") as log:
            log.write(command["type"] + "\n")
        if command["type"] != "input":
            continue
        offered += 1
        if offered == 1:
            sys.stdout.buffer.write({first!r})
            sys.stdout.buffer.flush()
        else:
            print(json.dumps({{"version": 3, "event": {{
                "type": "turn_started", "turn_id": "second", "origin": "input",
                "keys": [command["key"]], "generation": 1,
            }}}}), flush=True)
    with open("native-commands", "a") as log:
        log.write("EOF\n")
    sys.exit(0)
"""


async def test_native_commit_and_eof_use_the_managed_delivery_lane(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    agent = on_meiva(home)
    _ = converge_skills(home / "skills", {})
    runtime = agent.boot()
    inbox_id = submit_chat(agent.writes, "First input")
    key = combined_input_key(AGENT, [inbox_id])
    identity = str(AGENT)
    committed = CommittedTurn(
        ref=TurnRef(session_id=identity, turn_id="first", checkpoint_id="sealed"),
        status="completed",
        started_at=None,
        ended_at=runtime.clock.now(),
        inputs=(
            CommittedInput(input_key=key, input_uuid=UUID(input_uuid(key)), inbox_id=inbox_id),
        ),
        reply=f"{DISPLAY_TO_USER}\nFirst reply",
        items=(),
        context=None,
    )
    terminal = TurnCompleted(
        "first",
        identity,
        "",
        "success",
        False,
        False,
        "end_turn",
        1,
        0,
        Usage(),
        None,
        None,
        (),
        committed=committed,
    )
    frames = dump_event(TurnStarted("first", TurnOrigin.INPUT, (key,), 1)) + dump_event(terminal)
    cli = _NATIVE_SESSION.format(
        ready=dump_event(SessionStarted(identity, None, None)), first=frames
    )
    header, records = _HARNESS.format(python=sys.executable).split("request = ", 1)
    executable = home / "meiva-harness"
    _ = executable.write_text(header + cli + "request = " + records, encoding="utf-8")
    executable.chmod(0o755)

    config = meiva_config(home, executable)
    sessions = MeivaHarnessSessions(
        lambda _: config,
        agent.writes,
        clock=runtime.clock,
        input_context=input_context(agent.writes, runtime.clock),
    )
    driver = build_host_drivers(
        agent.writes, runtime, sessions, RecordedCallBooks(agent.writes, load_price_book())
    )
    delivery = DeliveryService(
        agent.writes, runtime.clock, driver, mint_selection=lambda: "selection", admit=driver.ready
    )
    wake, stop = asyncio.Event(), asyncio.Event()
    lane = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        async with asyncio.timeout(8):
            while True:
                with agent.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
                    turn = read_projected_turn_for_inbox(conn, inbox_id)
                if turn is not None and turn.reply_item_id is not None:
                    assert turn.result.checkpoint_id == "sealed"
                    break
                await asyncio.sleep(0.01)
            _ = submit_chat(agent.writes, "Second input")
            wake.set()
            while delivery.running_turn_id(AGENT) is None:
                await asyncio.sleep(0.01)
    finally:
        stop.set()
        await asyncio.wait_for(lane, 8)
    assert (home / "native-commands").read_text().splitlines() == ["input", "input", "EOF"]


async def test_a_harness_cannot_verify_absence_for_offers_from_before_the_handoff(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    agent = on_meiva(home)
    runtime = agent.boot()
    before = submit_chat(agent.writes, "Input offered to Claude")
    handoff = submit_chat(agent.writes, "Harness handoff")
    after = submit_chat(agent.writes, "Input offered to Meiva")
    config = meiva_config(home, _record_cli(home))
    database = checkpoint_database(config.meiva_home, AGENT)
    database.parent.mkdir(parents=True)
    database.touch()

    with agent.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        switched = inbound_received_at(conn, handoff)
        assert switched is not None
        for inbox_id, offset in ((before, -1), (after, 1)):
            record_delivery_batch(
                conn,
                combined_input_key(AGENT, [inbox_id]),
                [inbox_id],
                agent=AGENT,
                created_at=(switched + timedelta(seconds=offset)).isoformat(),
            )
    runtime.store.save(
        AGENT,
        StoredRuntimePin(
            harness=Harness.MEIVA,
            model=config.model,
            transition=HarnessTransition(
                from_harness=Harness.CLAUDE_CODE,
                to_harness=Harness.MEIVA,
                reason="fixture switch",
                decided_at=switched,
                inbox_id=handoff,
            ),
        ),
        switched=True,
    )
    sessions = MeivaHarnessSessions(
        lambda _: config,
        agent.writes,
        clock=runtime.clock,
        input_context=input_context(agent.writes, runtime.clock),
    )
    driver = build_host_drivers(
        agent.writes, runtime, sessions, RecordedCallBooks(agent.writes, load_price_book())
    )
    assert await driver.startup(AGENT) == frozenset({before})
