from __future__ import annotations

import json
import sqlite3
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import BaseModel

from agent.runtime.native.sqlite_checkpoint import read_native_checkpoint
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.runtime_locators import MAX_BODY_BATCH, anchor_digest
from base.agents.runtime_events.model import wire_key
from base.agents.runtime_events.provider_binding import (
    import_record_binding,
    list_record_binding_ids,
    read_record_binding,
)
from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import CLUSTER
from base.db.sqlite.write import MIN_SQLITE_VERSION, read_transaction, write_transaction
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, extend_jsonl_anchor
from scripts.data_plane_ops.tests.authority_conversion_fixtures import (
    SourceRow,
    agent_db,
    cut,
    pg_row,
    placement_fixture,
    stage,
)

_BINDING = UUID("0198c1a0-0000-7000-8000-000000000001")
_SESSION = "2a38010f-0000-4000-8000-000000000001"
_START = "11" * 32
_MESSAGE = {
    "uuid": "synthetic-row",
    "type": "assistant",
    "sessionId": _SESSION,
    "timestamp": "2026-12-12T08:00:01.000Z",
    "message": {
        "id": "synthetic-message",
        "role": "assistant",
        "content": [{"type": "text", "text": "Synthetic provider content"}],
        "stop_reason": "end_turn",
    },
}
_LINE = json.dumps(_MESSAGE).encode() + b"\n"


def _event(seq: int, *, faulty_block: bool) -> SourceRow:
    return pg_row(
        "agent_runtime_events",
        agent_id=1,
        seq=seq,
        epoch=0,
        binding_id=str(_BINDING),
        checkpoint_id=None,
        provenance="provider",
        kind="reply",
        visible=True,
        source_key="\\x" + seq.to_bytes(32).hex(),
        start_pos=0,
        end_pos=len(_LINE),
        block_pos=999 if faulty_block else 0,
        anchor_digest="\\x" + anchor_digest(_MESSAGE),
        record_body_unavailable=False,
    )


def _provider_cut(fault: str = "", *, native: list[SourceRow] | None = None) -> bytes:
    binding = pg_row(
        "runtime_record_bindings",
        binding_id=str(_BINDING),
        agent_id=1,
        epoch=0,
        session_id=_SESSION,
        harness="codex" if fault == "harness" else "claude_code",
        revision=3,
        placement_revision=2,
    )
    watermark = pg_row(
        "runtime_source_watermarks",
        binding_id=str(_BINDING),
        source_kind="record",
        record_revision="rev-1",
        epoch_start=0,
        complete_position=MAX_BLOCK_BYTES + 1 if fault == "span" else len(_LINE),
        start_anchor_digest=None if fault == "start_anchor" else _START,
        seal_id=None if fault == "seal" else "420f5750-4477-43c3-8c56-c2177d5f1fcc",
        anchor_digest=extend_jsonl_anchor(_START, _LINE),
    )
    total = MAX_BODY_BATCH + 1 if fault == "multi_batch" else 1
    events = [_event(seq, faulty_block=fault == "block") for seq in range(1, total + 1)]
    return cut(
        [
            pg_row("agents", id=1, created_at="2025-02-03T04:05:06+00:00"),
            binding,
            *([] if fault == "watermark" else [watermark]),
            *events,
            pg_row(
                "agent_publications",
                id=7,
                agent_id=1,
                source_key="legacy-reply",
                mode="naive",
                content=None,
                suggestions=[],
                runtime_source_key="\\x" + (1).to_bytes(32).hex(),
                created_at="2025-02-03T04:06:06+00:00",
            ),
            pg_row("agent_publication_seen", agent_id=1, seen_id=7),
            *(native or []),
        ],
        watermarks=True,
        native=native is not None,
    )


def _copies(tmp_path: Path, *, missing: bool = False) -> Path:
    manifest = json.loads((tmp_path / "identity-preview/source-manifest.json").read_bytes())
    agent: str = manifest["agents"][0]["agent_uuid"]
    root = tmp_path / "staged-copies"
    workspace = root / agent / "workspace"
    workspace.mkdir(parents=True)
    path = project_record_path(root / agent / "claude", workspace, _SESSION)
    path.parent.mkdir(parents=True)
    if not missing:
        _ = path.write_bytes(_LINE)
    return root


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires writer SQLite pin"
)
def test_provider_stage_preserves_binding_and_replays(tmp_path: Path) -> None:
    content = _provider_cut()
    signed, _ = placement_fixture(tmp_path, content)
    copies = _copies(tmp_path)
    assert (
        stage(
            tmp_path, content, cluster=CLUSTER, node="mini", placement=signed, claude_records=copies
        )
        == 0
    )
    database, agent = agent_db(tmp_path, 1)
    _assert_provider_readback(database, agent)
    receipt = tmp_path / "staging/publication-stage/receipt.json"
    before = receipt.read_bytes()
    report = json.loads(before)["agents"][0]["provider_bindings"][0]
    assert report["binding_id"] == str(_BINDING)
    assert report["locator_count"] == len(report["event_source_sha256"]) == 1
    assert b"Synthetic provider content" not in before
    assert (
        stage(
            tmp_path, content, cluster=CLUSTER, node="mini", placement=signed, claude_records=copies
        )
        == 0
    )
    assert receipt.read_bytes() == before


def _assert_provider_readback(database: Path, agent: UUID) -> None:
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        assert list_record_binding_ids(conn) == (_BINDING,)
        stored = read_record_binding(conn, _BINDING)
        assert stored is not None
        locator = stored.batch.locators[0]
        assert locator.seq == "1"
        assert locator.source_key == wire_key((1).to_bytes(32))
        assert locator.block == 0 and locator.anchor == anchor_digest(_MESSAGE)
        assert stored.start_anchor == _START
        state = AgentAuthorityStore(CLUSTER, agent, "mini").read(conn)
        assert state.status is AuthorityStatus.RELINQUISHED and not state.writable


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("multi_batch", "provider_binding_requires_complete_single_batch"),
        ("span", "provider_binding_sealed_extent_over_budget"),
        ("watermark", "missing_provider_watermark"),
        ("seal", "invalid_provider_binding_evidence"),
        ("start_anchor", "invalid_provider_binding_evidence"),
        ("block", "provider_record_body"),
        ("harness", "unsupported_provider_harness"),
        ("copy", "provider_record_unreadable"),
    ],
)
def test_provider_refusal_preserves_source_rows_without_opening_destination(
    tmp_path: Path, fault: str, reason: str
) -> None:
    content = _provider_cut(fault)
    signed, _ = placement_fixture(tmp_path, content)
    copies = _copies(tmp_path, missing=fault == "copy")
    assert (
        stage(
            tmp_path, content, cluster=CLUSTER, node="mini", placement=signed, claude_records=copies
        )
        == 1
    )
    (refusal,) = (tmp_path / "staging").glob("refused-evidence-*.json")
    manifest = json.loads(refusal.read_bytes())
    binding = manifest["tables"]["runtime_record_bindings"]["rows"][0]
    assert binding["key"] == [str(_BINDING)]
    assert binding["status"] == "refused" and binding["reason"] == reason
    raw_binding = next(
        line
        for line in content.splitlines()[1:]
        if json.loads(line)["table"] == "runtime_record_bindings"
    )
    assert binding["sha256"] == sha256(raw_binding).hexdigest()
    event_rows = manifest["tables"]["agent_runtime_events"]["rows"]
    assert len(event_rows) == (MAX_BODY_BATCH + 1 if fault == "multi_batch" else 1)
    assert all(event["status"] == "refused" for event in event_rows)
    assert not (tmp_path / "staging/publication-stage").exists()


def _native_rows(*, missing_blob: bool = False) -> list[SourceRow]:
    serde = CheckpointSerializer(allowed_msgpack_modules=None)
    blob_type, blob = serde.dumps_typed("native-state")
    write_type, write = serde.dumps_typed("native-pending")
    checkpoint = json.dumps(
        {
            "v": 4,
            "id": "01",
            "ts": "2026-12-13T00:00:00+00:00",
            "channel_values": {},
            "channel_versions": {"value": "1"},
            "versions_seen": {},
        }
    )
    nodes = [
        pg_row(
            "checkpoints",
            thread_id="1",
            checkpoint_ns="",
            checkpoint_id="01",
            parent_checkpoint_id=None,
            type=None,
            checkpoint=checkpoint,
            metadata='{"legacy_number":0.12345678901234567890123456789}',
        ),
        pg_row(
            "checkpoint_writes",
            thread_id="1",
            checkpoint_ns="",
            checkpoint_id="01",
            task_id="legacy-task",
            task_path="path",
            idx=-1,
            channel="pending",
            type=write_type,
            blob="\\x" + write.hex(),
        ),
    ]
    if not missing_blob:
        nodes.append(
            pg_row(
                "checkpoint_blobs",
                thread_id="1",
                checkpoint_ns="",
                channel="value",
                version="1",
                type=blob_type,
                blob="\\x" + blob.hex(),
            )
        )
    return nodes


def _stage_all(tmp_path: Path, content: bytes, signed: list[str], copies: Path) -> int:
    return stage(
        tmp_path,
        content,
        cluster=CLUSTER,
        node="mini",
        placement=signed,
        claude_records=copies,
        native=True,
    )


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires writer SQLite pin"
)
def test_combined_stage_uses_same_db_and_reopens_read_only(tmp_path: Path) -> None:
    content = _provider_cut(native=_native_rows())
    signed, _ = placement_fixture(tmp_path, content)
    copies = _copies(tmp_path)
    assert _stage_all(tmp_path, content, signed, copies) == 0
    database, agent = agent_db(tmp_path, 1)
    _assert_provider_readback(database, agent)
    with read_transaction(database, timeout_s=0) as conn:
        observed = read_native_checkpoint(conn, thread_id="1", checkpoint_id="01")
        assert observed is not None
        assert observed.checkpoint["channel_values"]["value"] == "native-state"
        assert observed.pending_writes == [("legacy-task", "pending", "native-pending")]
    receipt = tmp_path / "staging/publication-stage/receipt.json"
    before = receipt.read_bytes()
    database_before = database.read_bytes()
    assert _stage_all(tmp_path, content, signed, copies) == 0
    assert database.read_bytes() == database_before
    assert receipt.read_bytes() == before
    native = json.loads(before)["agents"][0]["native_checkpoints"]
    assert native["cold_read_leaves"] == [["", "01"]]
    assert {table: row["count"] for table, row in native["source_rows"].items()} == {
        "checkpoints": 1,
        "checkpoint_blobs": 1,
        "checkpoint_writes": 1,
    }


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires writer SQLite pin"
)
def test_completed_stage_refuses_agent_directory_link_outside_staging(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    content = _provider_cut(native=_native_rows())
    signed, _ = placement_fixture(tmp_path, content)
    copies = _copies(tmp_path)
    assert _stage_all(tmp_path, content, signed, copies) == 0
    database, _ = agent_db(tmp_path, 1)
    receipt = tmp_path / "staging/publication-stage/receipt.json"
    receipt_before = receipt.read_bytes()
    database_before = database.read_bytes()
    outside = tmp_path / "outside-agent"
    _ = database.parent.rename(outside)
    outside.chmod(0o755)
    database.parent.symlink_to(outside, target_is_directory=True)

    with pytest.raises(SystemExit) as failed:
        _ = _stage_all(tmp_path, content, signed, copies)

    assert failed.value.code == 2
    assert "staging directory" in capsys.readouterr().err
    assert outside.stat().st_mode & 0o777 == 0o755
    assert (outside / database.name).read_bytes() == database_before
    assert receipt.read_bytes() == receipt_before


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires writer SQLite pin"
)
def test_late_native_failure_rolls_back_origin_provider_and_publication(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    content = _provider_cut(native=_native_rows(missing_blob=True))
    signed, _ = placement_fixture(tmp_path, content)
    copies = _copies(tmp_path)
    with pytest.raises(SystemExit) as failed:
        stage(
            tmp_path,
            content,
            cluster=CLUSTER,
            node="mini",
            placement=signed,
            claude_records=copies,
            native=True,
        )
    assert failed.value.code == 2
    assert "checkpoint_blobs ('1', '', 'value', '1')" in capsys.readouterr().err
    database, _ = agent_db(tmp_path, 1)
    with read_transaction(database, timeout_s=0) as conn:
        assert conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall() == []
    assert not (tmp_path / "staging/publication-stage/receipt.json").exists()


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires writer SQLite pin"
)
@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("DELETE FROM native_checkpoints", "missing"),
        (
            "INSERT INTO native_checkpoint_blobs SELECT thread_id, checkpoint_ns, channel, '2', type, blob FROM native_checkpoint_blobs",
            "unexpected",
        ),
        ("UPDATE native_checkpoint_writes SET thread_id = '2'", "different thread"),
    ],
)
def test_completed_combined_stage_rejects_native_inventory_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mutation: str, expected: str
) -> None:
    content = _provider_cut(native=_native_rows())
    signed, _ = placement_fixture(tmp_path, content)
    copies = _copies(tmp_path)
    assert _stage_all(tmp_path, content, signed, copies) == 0
    database, _ = agent_db(tmp_path, 1)
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        _ = conn.execute(mutation)
    before = database.read_bytes()
    with pytest.raises(SystemExit) as failed:
        _stage_all(tmp_path, content, signed, copies)
    assert failed.value.code == 2
    assert expected in capsys.readouterr().err
    assert database.read_bytes() == before


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires writer SQLite pin"
)
@pytest.mark.parametrize("missing", [False, True])
def test_completed_combined_stage_rejects_provider_inventory_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], *, missing: bool
) -> None:
    content = _provider_cut(native=_native_rows())
    signed, _ = placement_fixture(tmp_path, content)
    copies = _copies(tmp_path)
    assert _stage_all(tmp_path, content, signed, copies) == 0
    db_path, _ = agent_db(tmp_path, 1)
    with write_transaction(db_path, darwin=False, timeout_s=0) as conn:
        binding = read_record_binding(conn, _BINDING)
        assert binding is not None
        if missing:
            _ = conn.execute("DELETE FROM provider_record_locators")
            _ = conn.execute("DELETE FROM provider_record_bindings")
        else:
            unexpected_id = UUID("6300f0aa-416d-4c60-bfab-75065144892b")
            batch = binding.batch.model_copy(update={"binding_id": unexpected_id})
            _ = import_record_binding(conn, batch, start_anchor=binding.start_anchor)
    before = db_path.read_bytes()
    with pytest.raises(SystemExit) as failed:
        _stage_all(tmp_path, content, signed, copies)
    assert failed.value.code == 2
    assert "provider binding inventory differs from the source" in capsys.readouterr().err
    assert db_path.read_bytes() == before


class _PluginStateFixture(BaseModel):
    value: str


def test_native_unavailable_serializer_type_preserves_blob_key(tmp_path: Path) -> None:
    rows = _native_rows()
    serde = CheckpointSerializer(allowed_msgpack_modules=None)
    tag, payload = serde.dumps_typed(_PluginStateFixture(value="synthetic plugin data"))
    blob = next(row for row in rows if row["table"] == "checkpoint_blobs")
    blob["row"].update(type=tag, blob="\\x" + payload.hex())
    content = _provider_cut(native=rows)
    signed, _ = placement_fixture(tmp_path, content)
    copies = _copies(tmp_path)
    assert _stage_all(tmp_path, content, signed, copies) == 1
    (refusal,) = (tmp_path / "staging").glob("refused-evidence-*.json")
    manifest = json.loads(refusal.read_bytes())
    entry = manifest["tables"]["checkpoint_blobs"]["rows"][0]
    assert entry["key"] == ["1", "", "value", "1"]
    assert entry["status"] == "refused"
    assert not (tmp_path / "staging/publication-stage").exists()


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < MIN_SQLITE_VERSION, reason="requires writer SQLite pin"
)
def test_combined_retry_retains_a_missing_copy_refusal_without_rewriting_receipt(
    tmp_path: Path,
) -> None:
    content = _provider_cut(native=_native_rows())
    signed, _ = placement_fixture(tmp_path, content)
    copies = _copies(tmp_path)
    assert _stage_all(tmp_path, content, signed, copies) == 0
    database, agent = agent_db(tmp_path, 1)
    stage_root = tmp_path / "staging"
    receipt = stage_root / "publication-stage/receipt.json"
    source = stage_root / "source-manifest.json"
    saved = (database.read_bytes(), receipt.read_bytes(), source.read_bytes())
    agent_root = copies / str(agent)
    record = project_record_path(agent_root / "claude", agent_root / "workspace", _SESSION)
    record.unlink()
    assert _stage_all(tmp_path, content, signed, copies) == 1
    (refusal,) = stage_root.glob("refused-evidence-*.json")
    assert json.loads(refusal.read_bytes())["tables"]["runtime_record_bindings"]["rows"][0][
        "key"
    ] == [str(_BINDING)]
    assert (database.read_bytes(), receipt.read_bytes(), source.read_bytes()) == saved
    _ = record.write_bytes(_LINE)
    assert _stage_all(tmp_path, content, signed, copies) == 0
    assert (database.read_bytes(), receipt.read_bytes(), source.read_bytes()) == saved
