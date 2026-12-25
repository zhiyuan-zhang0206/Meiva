from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from threading import get_ident
from typing import Literal
from uuid import UUID

import pytest

from base.agents.messages.reply_intent import HIDE_FROM_USER, REPLY_INVISIBLE_RESEND
from base.api_contracts.host.health import SideServiceHealth
from base.clock.tests.fakes import clock_at
from base.daemon.side_services import SideServices
from base.db.sqlite.schema import SchemaVersionError
from base.lm.harness.antigravity.transcript.input_store import (
    input_row_digest,
    inputs_path,
    text_sha256,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from base.lm.pricing.archive import load_price_book
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import (
    HostAttentionService,
    ensure_host_db,
    summarize_host_attention,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity import (
    LocalHostActivity,
    merge_activity,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity_contracts import (
    ActivityRequest,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.startup import (
    ObservationCommit,
    record_observations,
)
from meiva_meta_harness.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysis,
    RecordAnalysisBatch,
    RecordAnalysisKey,
    load_record_analysis,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import RecordProfile
from meiva_meta_harness.browser_http.contracts.attention import AttentionFocusIn
from meiva_meta_harness.domain.inbox.attention.model import UserSend

from .test_usage_ledger import (
    AGENT,
    NOW,
    SESSION,
    build_node,
    inbox_key,
    project,
    write_agy_fixture,
    write_claude_fixture,
    write_codex_fixture,
)


@pytest.mark.parametrize("harness", ["codex", "antigravity"])
async def test_a_hidden_answer_to_the_user_is_asked_for_in_other_cli_records_too(
    tmp_path: Path, harness: Literal["codex", "antigravity"]
) -> None:
    writes = build_node(tmp_path / "home")
    key = inbox_key(writes, harness)
    write, answers = (
        (write_codex_fixture, ('"ok"',))
        if harness == "codex"
        else (write_agy_fixture, ('"step 1"', '"final"'))
    )
    home, record = write(tmp_path, key)
    text = record.read_text()
    for answer in answers:
        assert answer in text
        text = text.replace(answer, json.dumps(f"{HIDE_FROM_USER}\nDone."))
    _ = record.write_text(text)
    for _time in range(2):
        _ = await project(writes, ExternalRecordSource(harness, home), key, "model")
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert conn.execute(
            "SELECT content FROM host_inbox WHERE operation_key LIKE 'reply-visibility:%'"
        ).fetchall() == [(REPLY_INVISIBLE_RESEND,)]


async def test_activity_reads_exact_window_from_canonical_ledger_and_projection(
    tmp_path: Path,
) -> None:
    writes = build_node(tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    key = inbox_key(writes, "claude")
    claude_home, _ = write_claude_fixture(tmp_path, workspace, key)
    _ = await project(
        writes,
        ExternalRecordSource("claude_code", claude_home, workspace),
        key,
        "claude-sonnet-5-5",
    )

    host_db = ensure_host_db(tmp_path / "home" / "state")
    attention = HostAttentionService(
        tmp_path / "home" / "turn-activity.sqlite3",
        host_db,
        "mini",
        False,
        lambda: NOW,
    )
    attention.check()
    reader = LocalHostActivity(
        "mini",
        lambda: NOW,
        writes,
        lambda: (AGENT,),
        load_price_book(),
        attention,
    )
    request = ActivityRequest(ingress="mini", as_of=NOW + timedelta(seconds=1), hours=1)
    local = reader.snapshot(request, running=1)
    snap = merge_activity(local, (), ("air",), None)
    assert snap.unavailable_hosts == ("air",)
    assert snap.running == 1
    assert snap.activity is not None and snap.activity.agents == 1
    assert snap.activity.started == snap.activity.completed == 1
    assert snap.tokens is not None and snap.tokens.input > 0
    assert snap.subscription_cost_usd is not None and snap.subscription_cost_usd > 0
    assert snap.cost_usd == 0.0
    later = request.model_copy(update={"hours": 0, "as_of": NOW + timedelta(minutes=6)})
    assert reader.snapshot(later, running=0).turn_activity_hourly == ()


async def test_local_host_activity_tracks_and_summarizes_attention(tmp_path: Path) -> None:
    now = NOW
    host_db = ensure_host_db(tmp_path / "home" / "state")
    seq = iter(("span-1", "span-2", "span-3"))
    attention = HostAttentionService(
        tmp_path / "home" / "turn-activity.sqlite3",
        host_db,
        "mini",
        False,
        lambda: now,
        mint_span_id=lambda: next(seq),
    )
    attention.check()

    status, _, _ = await attention.record_focus(
        AttentionFocusIn.model_validate_json(
            b'{"client_id":"tab-a","agent_uuid":"0190a000-0000-7000-8000-000000000305"}'
        )
    )
    assert status == 202
    now += timedelta(seconds=20)
    attention.record_user_send(
        UUID("0190a000-0000-7000-8000-000000000305"), now - timedelta(seconds=5)
    )
    status, _, _ = await attention.record_focus(
        AttentionFocusIn.model_validate_json(
            b'{"client_id":"tab-a","agent_uuid":"0190a000-0000-7000-8000-000000000306"}'
        )
    )
    assert status == 202
    now += timedelta(minutes=2)
    status, _, _ = await attention.record_focus(
        AttentionFocusIn.model_validate_json(b'{"client_id":"tab-a","agent_uuid":null}')
    )
    assert status == 202

    start = now - timedelta(hours=1)
    until = now + timedelta(microseconds=1)
    found = attention.read(start, until)
    assert found is not None
    spans, sends = found
    events = tuple(event for span in spans for event in span.events())
    messages = tuple(UserSend(at=row.at, agent_uuid=row.agent_uuid) for row in sends)
    snap = summarize_host_attention(events, messages, since=start, until=until)
    assert (snap.switches, snap.looks, snap.glances, snap.looks_without_message, snap.messages) == (
        1,
        2,
        1,
        1,
        1,
    )
    assert snap.focused_seconds == 140.0
    assert snap.mean_look_seconds == 70.0
    assert snap.quiet_seconds is None
    tz_snap = summarize_host_attention(
        events,
        messages,
        since=start,
        until=until,
        default_timezone="America/Los_Angeles",
    )
    assert tz_snap.quiet_seconds == 140.0


def _write_agy_replay(path: Path, keys: tuple[str, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as record, inputs_path(path).open("w", encoding="utf-8") as journal:
        for index, key in enumerate(keys):
            offset = record.tell()
            prompt = {
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "step_index": 2 * index,
                "content": "<USER_REQUEST>\nhello\n</USER_REQUEST>",
            }
            reply = {
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "step_index": 2 * index + 1,
                "content": "MEIVA_DISPLAY_TO_USER\n" + "reply " * 512,
            }
            _ = record.write((json.dumps(prompt) + "\n" + json.dumps(reply) + "\n").encode())
            sent = {
                "kind": "sent",
                "key": key,
                "min_offset": offset,
                "text_sha256": text_sha256("hello"),
                "image_count": 0,
            }
            bound = {
                "kind": "bound",
                "key": key,
                "offset": offset,
                "row_digest": input_row_digest(prompt),
            }
            _ = journal.write(json.dumps(sent) + "\n" + json.dumps(bound) + "\n")


@pytest.mark.parametrize("reuse_scan", [False, True])
async def test_large_antigravity_replay_uses_one_analysis(
    tmp_path: Path, *, reuse_scan: bool
) -> None:
    writes = build_node(tmp_path / "host")
    keys = tuple(inbox_key(writes, "hello") for _ in range(240))
    provider_home = tmp_path / "agy"
    path = transcript_paths(SESSION, home=provider_home)[0]
    _write_agy_replay(path, keys)
    profile = RecordProfile("antigravity", provider_home)
    source = ExternalRecordSource("antigravity", provider_home)
    loaded: list[RecordAnalysisKey] = []
    main_thread = get_ident()

    def load(key: RecordAnalysisKey, inputs: Sequence[str]) -> RecordAnalysis | None:
        assert get_ident() != main_thread
        loaded.append(key)
        return load_record_analysis(key, inputs)

    analyses = RecordAnalysisBatch(load)
    scan = await asyncio.to_thread(
        scan_external_record,
        source,
        SESSION,
        keys,
        now=NOW,
        analyses=analyses if reuse_scan else None,
    )
    assert len(scan.turns) == len(keys) and not scan.gaps
    committed = await record_observations(
        writes,
        clock_at(NOW),
        lambda _agent, _: profile,
        AGENT,
        scan.turns,
        (),
        analyses=analyses,
    )
    assert not committed.gaps
    assert tuple(item.observation for item in committed.turns) == scan.turns
    assert loaded == [("antigravity", provider_home, None, SESSION)]
    path.unlink()
    inputs_path(path).unlink()
    skipped = await record_observations(
        writes,
        clock_at(NOW),
        lambda _agent, _: profile,
        AGENT,
        scan.turns,
        (),
        analyses=RecordAnalysisBatch(load),
    )
    assert skipped.turns == skipped.gaps == ()
    assert len(loaded) == 1


@pytest.mark.parametrize("harness", ["claude_code", "codex"])
async def test_external_turns_share_batch_analysis(
    tmp_path: Path, harness: Literal["claude_code", "codex"]
) -> None:
    writes = build_node(tmp_path / "host")
    first, second = (inbox_key(writes, "go") for _ in range(2))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if harness == "claude_code":
        home, path = write_claude_fixture(tmp_path, workspace, first)
        _, other = write_claude_fixture(tmp_path / "second", workspace, second)
        tail = other.read_bytes().replace(b"msg_claude_1", b"msg_claude_2")
        tail = tail.replace(
            b"00000000-0000-4000-8000-000000000001", b"00000000-0000-4000-8000-000000000003"
        )
        tail = tail.replace(
            b"00000000-0000-4000-8000-000000000002", b"00000000-0000-4000-8000-000000000004"
        )
    else:
        home, path = write_codex_fixture(tmp_path, first)
        _, other = write_codex_fixture(
            tmp_path / "second", second, codex_turn_id="0190a000-0000-7000-8000-000000000078"
        )
        tail = other.read_bytes().split(b"\n", 1)[1].replace(b'"id": "u1"', b'"id": "u2"')
        tail = tail.replace(b'"id": "a1"', b'"id": "a2"')
    with path.open("ab") as stream:
        _ = stream.write(tail)
    source = ExternalRecordSource(harness, home, workspace)
    profile = RecordProfile(harness, home, workspace)
    scan = scan_external_record(source, SESSION, (first, second), now=NOW)
    assert len(scan.turns) == 2 and not scan.gaps
    loaded: list[RecordAnalysisKey] = []

    def load(key: RecordAnalysisKey, inputs: Sequence[str]) -> RecordAnalysis | None:
        loaded.append(key)
        return load_record_analysis(key, inputs)

    result = await record_observations(
        writes,
        clock_at(NOW),
        lambda _agent, _: profile,
        AGENT,
        scan.turns,
        (),
        analyses=RecordAnalysisBatch(load),
    )
    assert not result.gaps
    assert tuple(item.observation for item in result.turns) == scan.turns
    assert loaded == [(harness, home, workspace, SESSION)]


@pytest.mark.parametrize("change", ["transcript", "journal"])
async def test_a_record_that_grows_during_projection_is_no_fault(
    tmp_path: Path, change: str
) -> None:
    writes = build_node(tmp_path / "host")
    first, second = inbox_key(writes, "hello"), inbox_key(writes, "hello again")
    provider_home = tmp_path / "agy"
    path = transcript_paths(SESSION, home=provider_home)[0]
    _write_agy_replay(path, (first, second))
    whole, inputs = path.read_bytes(), inputs_path(path).read_bytes()
    cut = len(whole) // 2
    assert whole[:cut].endswith(b"\n")
    _ = path.write_bytes(whole[:cut])
    source = ExternalRecordSource("antigravity", provider_home)

    async def read(during: Callable[[], None]) -> ObservationCommit:
        analyses = RecordAnalysisBatch(load_record_analysis)
        scan = scan_external_record(
            source, SESSION, (first, second), now=NOW, writer_alive=True, analyses=analyses
        )
        during()
        return await record_observations(
            writes,
            clock_at(NOW),
            lambda _agent, _: RecordProfile("antigravity", provider_home),
            AGENT,
            scan.turns,
            scan.gaps,
            analyses=analyses,
        )

    def grow() -> None:
        if change == "journal":
            inputs_path(path).touch()
        else:
            _ = path.write_bytes(whole)

    during = await read(grow)
    assert not during.gaps and [turn.observation.input_keys for turn in during.turns] == [(first,)]
    # The next read finds what was added, once.
    _ = path.write_bytes(whole)
    _ = inputs_path(path).write_bytes(inputs)
    after = await read(lambda: None)
    assert not after.gaps and [turn.observation.input_keys for turn in after.turns] == [(second,)]
    assert not (await read(lambda: None)).turns


def test_recorded_user_sends_are_kept_across_host_starts(tmp_path: Path) -> None:
    host_db = ensure_host_db(tmp_path / "home" / "state")
    turn_db = tmp_path / "home" / "turn-activity.sqlite3"
    attention = HostAttentionService(turn_db, host_db, "mini", False, lambda: NOW)
    attention.check()
    long_ago = NOW - timedelta(days=200)
    attention.record_user_send(UUID("0190a000-0000-7000-8000-000000000305"), long_ago)

    attention.check()

    found = attention.read(long_ago - timedelta(hours=1), long_ago + timedelta(hours=1))
    assert found is not None and [send.at for send in found[1]] == [long_ago]


async def _attention_is(side: SideServices, state: str) -> SideServiceHealth:
    async with asyncio.timeout(10):
        while True:
            (found,) = side.health()
            if found.state == state:
                return found
            await asyncio.sleep(0.01)


async def test_a_send_that_is_not_recorded_shows_until_one_is(tmp_path: Path) -> None:
    """The store opens and can be read; only the write of a send fails."""
    turn_db = tmp_path / "home" / "turn-activity.sqlite3"
    host_db = ensure_host_db(tmp_path / "home" / "state")
    attention = HostAttentionService(turn_db, host_db, "mini", False, lambda: NOW)
    async with asyncio.TaskGroup() as tasks:
        side = SideServices(tasks, asyncio.Event(), 0.01, longest_retry_s=0.01, check_s=0.01)
        await side.keep_open("attention", attention.check)
        _ = await _attention_is(side, "up")
        with closing(sqlite3.connect(turn_db)) as conn:
            _ = conn.execute(
                "CREATE TRIGGER refuse BEFORE INSERT ON user_sends "
                "BEGIN SELECT RAISE(ABORT, 'no room for a send'); END"
            )
        await asyncio.to_thread(attention.record_user_send, AGENT)
        found = await _attention_is(side, "degraded")
        assert found.reason is not None and "no room for a send" in found.reason

        with closing(sqlite3.connect(turn_db)) as conn:
            _ = conn.execute("DROP TRIGGER refuse")
        await asyncio.sleep(0.1)
        assert (await _attention_is(side, "degraded")).reason == found.reason
        await asyncio.to_thread(attention.record_user_send, AGENT)
        _ = await _attention_is(side, "up")
        side.stop.set()


def test_a_send_store_that_does_not_open_costs_only_the_attention_summary(tmp_path: Path) -> None:
    writes = build_node(tmp_path / "home")
    turn_db = tmp_path / "home" / "turn-activity.sqlite3"
    with closing(sqlite3.connect(turn_db)) as conn:
        _ = conn.execute("PRAGMA user_version = 99")
    attention = HostAttentionService(
        turn_db, ensure_host_db(tmp_path / "home" / "state"), "mini", False, lambda: NOW
    )
    with pytest.raises(SchemaVersionError):
        attention.check()

    # A user's message goes through here, so it must not fail with the store.
    attention.record_user_send(AGENT)
    reader = LocalHostActivity(
        "mini", lambda: NOW, writes, lambda: (AGENT,), load_price_book(), attention
    )
    request = ActivityRequest(ingress="mini", as_of=NOW, hours=1)
    local = reader.snapshot(request, running=1)
    assert (local.attention_spans, local.user_sends) == (None, None)
    usage = merge_activity(local, (), (), None)
    assert usage.attention is None and usage.running == 1
