import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import closing
from itertools import pairwise
from pathlib import Path
from uuid import UUID

import pytest
import zstandard

from base.agents.history.runtime_locators import (
    RecordBodyLocator,
    RecordHarness,
    anchor_digest,
    source_key,
)
from base.agents.runtime_events.provider_binding import (
    BindingConflictError,
    RecordBindingRange,
    StagedRecordBindingError,
    ensure_binding_schema,
    import_record_bindings,
    iter_record_binding_batches,
    list_record_binding_ids,
    read_record_binding,
    read_record_binding_range,
    staged_record_binding_batches,
)
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, extend_jsonl_anchor

_SESSION = "2a38010f-0000-4000-8000-000000000001"
_BINDING = UUID("0198c1a0-0000-7000-8000-000000000001")
_ANCHOR = "11" * 32
_TIME = "2026-12-12T08:00:00.000Z"


def _reply(harness: RecordHarness, index: int) -> dict[str, object]:
    if harness == "claude_code":
        return {
            "uuid": f"row-{index}",
            "type": "assistant",
            "sessionId": _SESSION,
            "timestamp": _TIME,
            "message": {
                "id": f"msg-{index}",
                "role": "assistant",
                "content": [{"type": "text", "text": f"reply {index}"}],
                "stop_reason": "end_turn",
            },
        }
    if harness == "codex":
        return {
            "type": "event_msg",
            "timestamp": _TIME,
            "payload": {
                "type": "item_completed",
                "thread_id": _SESSION,
                "turn_id": f"turn-{index}",
                "started_at_ms": 1797062400000,
                "completed_at_ms": 1797062400001,
                "item": {
                    "type": "AgentMessage",
                    "id": f"msg-{index}",
                    "content": [{"type": "Text", "text": f"reply {index}"}],
                    "phase": "final_answer",
                },
            },
        }
    return {
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": _TIME,
        "content": f"reply {index}",
        "step_index": index,
    }


def _line(row: Mapping[str, object]) -> bytes:
    return json.dumps(row).encode() + b"\n"


def _fixture(
    path: Path,
    harness: RecordHarness,
    rows: Iterable[tuple[Mapping[str, object], bool]],
    *,
    floor: int = 0,
) -> tuple[RecordBindingRange, tuple[RecordBodyLocator, ...]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    position, anchor = 0, _ANCHOR
    locators: list[RecordBodyLocator] = []
    with path.open("wb") as file:
        for index, (row, located) in enumerate(rows, start=1):
            line = _line(row)
            _ = file.write(line)
            end = position + len(line)
            if position >= floor:
                anchor = extend_jsonl_anchor(anchor, line)
            if located:
                locators.append(
                    RecordBodyLocator(
                        seq=str(index),
                        source_key=source_key(7, "record", str(index), "reply"),
                        start=position,
                        end=end,
                        block=0,
                        anchor=anchor_digest(row),
                    )
                )
            position = end
    return (
        RecordBindingRange(
            wire_version=1,
            agent_id=7,
            epoch=1,
            harness=harness,
            session_id=_SESSION,
            binding_id=_BINDING,
            binding_revision=3,
            placement_revision=2,
            record_revision="rev-1",
            floor=floor,
            sealed_end=position,
            start_anchor=_ANCHOR,
            seal_anchor=anchor,
        ),
        tuple(locators),
    )


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(tmp_path / "history.db", autocommit=True)) as connection:
        _ = connection.execute("PRAGMA foreign_keys = ON")
        ensure_binding_schema(connection)
        _ = connection.execute("BEGIN IMMEDIATE")
        yield connection
        _ = connection.execute("COMMIT")


@pytest.mark.parametrize("harness", ["claude_code", "codex", "antigravity"])
def test_a_large_event_count_keeps_one_binding_across_cold_read_and_retry(
    tmp_path: Path, conn: sqlite3.Connection, harness: RecordHarness
) -> None:
    path = tmp_path / _SESSION / ".system_generated" / "logs" / "transcript_full.jsonl"
    marker = {"type": "session_meta", "payload": {"id": _SESSION}}
    source: list[tuple[Mapping[str, object], bool]] = (
        [(marker, False)] if harness == "codex" else []
    )
    source.extend((_reply(harness, index), True) for index in range(270))
    scope, locators = _fixture(path, harness, source)
    assert not import_record_bindings(
        conn, scope, staged_record_binding_batches(path, scope, locators)
    )
    assert import_record_bindings(conn, scope, staged_record_binding_batches(path, scope, locators))
    assert list_record_binding_ids(conn) == (_BINDING,)
    _ = conn.execute("COMMIT")
    _ = conn.execute("BEGIN IMMEDIATE")
    with closing(
        sqlite3.connect((tmp_path / "history.db").as_uri() + "?mode=ro", uri=True)
    ) as cold:
        assert read_record_binding_range(cold, _BINDING) == scope
        parts = tuple(iter_record_binding_batches(cold, _BINDING))
        assert [len(part.locators) for part in parts] == [128, 128, 14]
        assert tuple(row for part in parts for row in part.locators) == locators
        with pytest.raises(ValueError, match="batch read interface"):
            _ = read_record_binding(cold, _BINDING)


def test_long_unlocated_gap_is_authenticated_and_far_locator_is_verified(tmp_path: Path) -> None:
    path = tmp_path / "long.jsonl"
    gap = {"type": "submit-queue", "payload": "a" * (256 * 1024)}
    rows = [
        (_reply("claude_code", 1), True),
        *[(gap, False)] * 65,
        (_reply("claude_code", 2), True),
    ]
    scope, locators = _fixture(path, "claude_code", rows)
    assert scope.sealed_end > MAX_BLOCK_BYTES
    parts = tuple(staged_record_binding_batches(path, scope, locators))
    assert len(parts) > 2
    assert any(not part.locators for part in parts)
    assert parts[-1].locators == locators[-1:]
    assert all(left.seal_anchor == right.start_anchor for left, right in pairwise(parts))
    with path.open("r+b") as opened:
        _ = opened.seek(locators[0].end + 100)
        _ = opened.write(b"z")
    with pytest.raises(StagedRecordBindingError, match="seal_anchor"):
        _ = list(staged_record_binding_batches(path, scope, locators))


def test_second_part_damage_rolls_back_even_if_caller_commits(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    path = tmp_path / "damaged.jsonl"
    scope, locators = _fixture(
        path, "claude_code", ((_reply("claude_code", i), True) for i in range(129))
    )
    bad = locators[-1].model_copy(update={"block": 99})
    with pytest.raises(StagedRecordBindingError, match=r"body \(seq 129\)"):
        _ = import_record_bindings(
            conn, scope, staged_record_binding_batches(path, scope, (*locators[:-1], bad))
        )
    assert read_record_binding_range(conn, _BINDING) is None


def test_storage_rejects_a_missing_part_or_a_duplicate_across_parts(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    path = tmp_path / "old-session.jsonl"
    scope, locators = _fixture(
        path, "claude_code", ((_reply("claude_code", i), True) for i in range(129))
    )
    first, last = tuple(staged_record_binding_batches(path, scope, locators))
    with pytest.raises(BindingConflictError, match="do not reach"):
        _ = import_record_bindings(conn, scope, (first,))
    replay = last.locators[0].model_copy(update={"seq": first.locators[0].seq})
    with pytest.raises(sqlite3.IntegrityError):
        _ = import_record_bindings(
            conn, scope, (first, last.model_copy(update={"locators": (replay,)}))
        )
    assert read_record_binding_range(conn, _BINDING) is None


def test_codex_compressed_offsets_are_logical_and_fork_floor_cannot_hide_wrong_thread(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rollout.jsonl"
    marker = {"type": "session_meta", "payload": {"id": _SESSION}}
    scope, locators = _fixture(
        path, "codex", [(marker, False), (_reply("codex", 1), True)], floor=len(_line(marker))
    )
    packed = path.with_suffix(".jsonl.zst")
    _ = packed.write_bytes(zstandard.ZstdCompressor().compress(path.read_bytes()))
    parts = tuple(staged_record_binding_batches(packed, scope, locators))
    assert len(parts) == 1
    assert parts[0].locators == locators
    wrong_header = _line({"type": "session_meta", "payload": {"id": "0" * len(_SESSION)}})
    _ = packed.write_bytes(
        zstandard.ZstdCompressor().compress(wrong_header + path.read_bytes()[scope.floor :])
    )
    with pytest.raises(StagedRecordBindingError, match="wrong_record"):
        _ = list(staged_record_binding_batches(packed, scope, locators))


def test_antigravity_binds_unmarked_jsonl_to_the_conversation_path(tmp_path: Path) -> None:
    wrong_path = tmp_path / "wrong-session" / ".system_generated" / "logs" / "transcript_full.jsonl"
    scope, locators = _fixture(wrong_path, "antigravity", [(_reply("antigravity", 1), True)])
    with pytest.raises(StagedRecordBindingError, match="wrong_record"):
        _ = list(staged_record_binding_batches(wrong_path, scope, locators))


def test_staged_empty_binding_remains_readable_without_growing_a_part(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    path = tmp_path / "empty.jsonl"
    scope, locators = _fixture(path, "claude_code", [])
    assert not import_record_bindings(
        conn, scope, staged_record_binding_batches(path, scope, locators)
    )
    assert read_record_binding_range(conn, _BINDING) == scope
    assert tuple(iter_record_binding_batches(conn, _BINDING)) == ()


def test_legacy_claude_sqlite_stays_readable_and_upgrades_in_place(tmp_path: Path) -> None:
    path, database = tmp_path / "input.jsonl", tmp_path / "legacy.db"
    scope, locators = _fixture(path, "claude_code", [(_reply("claude_code", 1), True)])
    part = next(staged_record_binding_batches(path, scope, locators))
    with closing(sqlite3.connect(database, autocommit=True)) as conn:
        _ = conn.execute("PRAGMA foreign_keys = ON")
        _ = conn.executescript(
            """
            CREATE TABLE provider_record_bindings (
                binding_id TEXT PRIMARY KEY, agent_id INTEGER, epoch INTEGER,
                harness TEXT CHECK (harness = 'claude_code'), session_id TEXT,
                binding_revision INTEGER, placement_revision INTEGER, record_revision TEXT,
                floor INTEGER, sealed_end INTEGER, seal_anchor TEXT, start_anchor TEXT
            );
            CREATE TABLE provider_record_locators (
                binding_id TEXT REFERENCES provider_record_bindings (binding_id),
                seq TEXT, source_key TEXT, start INTEGER, "end" INTEGER, block INTEGER, anchor TEXT,
                PRIMARY KEY (binding_id, seq), UNIQUE (binding_id, source_key)
            );
            """
        )
        _ = conn.execute(
            "INSERT INTO provider_record_bindings VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(scope.binding_id),
                scope.agent_id,
                scope.epoch,
                scope.harness,
                scope.session_id,
                scope.binding_revision,
                scope.placement_revision,
                scope.record_revision,
                scope.floor,
                scope.sealed_end,
                scope.seal_anchor,
                scope.start_anchor,
            ),
        )
        locator = locators[0]
        _ = conn.execute(
            "INSERT INTO provider_record_locators VALUES (?,?,?,?,?,?,?)",
            (
                str(_BINDING),
                locator.seq,
                locator.source_key,
                locator.start,
                locator.end,
                locator.block,
                locator.anchor,
            ),
        )
        read_before = read_record_binding(conn, _BINDING)
        assert read_before is not None and read_before.batch.locators == locators
        ensure_binding_schema(conn)
        assert read_record_binding(conn, _BINDING) == read_before
        assert tuple(iter_record_binding_batches(conn, _BINDING)) == (part,)
        _ = conn.execute("BEGIN IMMEDIATE")
        assert import_record_bindings(conn, scope, (part,))
        _ = conn.execute("COMMIT")
