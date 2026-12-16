from __future__ import annotations

import errno
import json
import multiprocessing
import os
from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Any, TypedDict
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.agents.to_user.delivery.read_state import import_seen_position, read_state
from base.agents.to_user.delivery.sqlite_store import (
    append_publication_content,
    ensure_publication_schema,
    latest_publication_id,
    read_publications,
)
from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.legacy_aliases import verify_legacy_aliases
from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    cluster_trust,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, ClusterTrust
from base.db.sqlite.write import write_transaction
from base.host.atomic_io import fsync_parent
from scripts.data_plane_ops.authority_conversion.__main__ import main, preflight
from scripts.data_plane_ops.authority_conversion.source import CutError, read_cut

_TABLES: tuple[str, ...] = (
    "agents",
    "agent_publications",
    "agent_publication_seen",
    "checkpoints",
    "checkpoint_writes",
    "runtime_record_bindings",
    "agent_runtime_events",
)
_BINDING = "0190a000-0000-4985-8716-d972d8eb3ce2"
_SOURCE_KEY = "\\x" + "a1" * 32


class _SourceRow(TypedDict):
    table: str
    row: dict[str, object]


def _pg_row(table: str, **values: object) -> _SourceRow:
    return {"table": table, "row": values}


def _agent(alias: int) -> _SourceRow:
    return _pg_row("agents", id=alias, created_at="2025-02-03T04:05:06.123456+00:00")


def _checkpoint(
    checkpoint_id: str, parent: str | None = None, *, boundary: bool = False
) -> _SourceRow:
    return _pg_row(
        "checkpoints",
        thread_id="2",
        checkpoint_ns="",
        checkpoint_id=checkpoint_id,
        parent_checkpoint_id=parent,
        metadata={"compact_boundary": boundary},
        checkpoint={"exact_numeric": 123456789012345678901234567890},
    )


def _write(checkpoint_id: str) -> _SourceRow:
    return _pg_row(
        "checkpoint_writes",
        thread_id="2",
        checkpoint_ns="",
        checkpoint_id=checkpoint_id,
        task_id="task",
        idx=0,
        blob="\\x0012",
    )


def _publication(
    publication_id: int,
    *,
    agent_id: int = 1,
    content: str | None = None,
    reference: str | None = None,
    mode: str = "naive",
) -> _SourceRow:
    return _pg_row(
        "agent_publications",
        id=publication_id,
        agent_id=agent_id,
        mode=mode,
        source_key=f"publication:{publication_id}",
        content=content,
        runtime_source_key=reference,
        created_at="2025-02-03T11:05:06.123456+07:00",
        suggestions=[],
    )


def _event(binding: str | None = _BINDING, *, epoch: int = 0) -> _SourceRow:
    return _pg_row(
        "agent_runtime_events",
        agent_id=1,
        seq=1,
        epoch=epoch,
        binding_id=binding,
        checkpoint_id=None,
        provenance="provider",
        kind="reply",
        visible=True,
        source_key=_SOURCE_KEY,
    )


def _cut(rows: list[_SourceRow], *, snapshot: str = "cut-1") -> bytes:
    counts = dict.fromkeys(_TABLES, 0)
    counts.update(Counter(record["table"] for record in rows))
    header = {
        "version": 1,
        "source_namespace": "0190a000-0000-44f8-8851-2cef175c6981",
        "snapshot": snapshot,
        "counts": counts,
    }
    return "".join(f"{json.dumps(line)}\n" for line in (header, *rows)).encode()


def _run(
    tmp_path: Path, content: bytes, *, staging: str = "staging"
) -> tuple[int, Path, dict[str, Any]]:
    src = tmp_path / "source.ndjson"
    src.write_bytes(content)
    out = tmp_path / staging
    code = main([str(src), "--sha256", sha256(content).hexdigest(), "--staging-dir", str(out)])
    manifest = out / "source-manifest.json"
    return code, manifest, json.loads(manifest.read_bytes())


def _assert_publication_plan(plan: dict[str, Any], content: bytes) -> None:
    assert plan["status"] == "validated"
    assert plan["source_sha256"] == sha256(content).hexdigest()
    assert [row["legacy_alias"] for row in plan["agents"]] == [1, 2]
    assert all(UUID(row["agent_uuid"]).version == 7 for row in plan["agents"])
    first, second = plan["agents"]
    assert [entry["id"] for entry in first["publications"]] == [2, 9, 11]
    assert [entry["representation"] for entry in first["publications"]] == [
        "reference",
        "inline",
        "absent",
    ]
    assert first["publication_upper_bound"] == 11
    assert first["seen_id"] == 5
    assert second["seen_id"] is None


def test_manifest_retries_with_stable_identity_and_original_publication_ids(tmp_path: Path) -> None:
    content = _cut(
        [
            _agent(1),
            _agent(2),
            _checkpoint("001"),
            _checkpoint("002", "001"),
            _write("002"),
            _pg_row(
                "runtime_record_bindings",
                binding_id=_BINDING,
                agent_id=1,
                epoch=0,
                session_id="synthetic-provider-session",
            ),
            _event(),
            _publication(2, reference=_SOURCE_KEY),
            _publication(4, agent_id=2, content="other agent", mode="sdk"),
            _publication(9, content="legacy inline"),
            _publication(11),
            _pg_row("agent_publication_seen", agent_id=1, seen_id=5),
        ]
    )
    stage = tmp_path / "staging"
    stage.mkdir()
    (stage / ".source-manifest.json.interrupted.tmp").write_text("{")
    status, path, plan = _run(tmp_path, content)
    pinned = path.read_bytes()
    inode = path.stat().st_ino
    assert status == 0
    _assert_publication_plan(plan, content)
    assert _run(tmp_path, content)[0] == 0
    assert path.read_bytes() == pinned
    assert path.stat().st_ino == inode
    assert _run(tmp_path, content, staging="new-staging")[1].read_bytes() == pinned


def _assert_row_conservation(tables: dict[str, Any], content: bytes) -> None:
    for table, report in tables.items():
        original = Counter(
            sha256(line).hexdigest()
            for line in content.splitlines()[1:]
            if json.loads(line)["table"] == table
        )
        ledger = Counter(row["sha256"] for row in report["rows"])
        assert ledger == original
        assert report["source_count"] == report["validated_count"] + report["refused_count"]
        assert (
            report["source_sha256"]
            == sha256("".join(sorted(original.elements())).encode()).hexdigest()
        )


def test_refusal_retains_source_rows_and_scopes_publication_seen(tmp_path: Path) -> None:
    content = _cut(
        [
            _agent(1),
            _agent(2),
            _checkpoint("100", "099", boundary=True),
            _checkpoint("101", "099", boundary=True),
            _write("098"),
            _event(binding=None),
            _publication(9, reference=_SOURCE_KEY),
            _publication(99, agent_id=2, content="other agent"),
            _pg_row("agent_publication_seen", agent_id=1, seen_id=99),
        ]
    )
    status, path, plan = _run(tmp_path, content)
    assert status == 1
    assert plan["status"] == "refused"
    assert _run(tmp_path, content)[1].read_bytes() == path.read_bytes()
    tables = plan["tables"]
    assert (
        tables["checkpoints"]["rows"][0]["reason"] == "compaction_anchor_requires_cold_read_proof"
    )
    assert tables["checkpoints"]["rows"][1]["reason"] == "missing_checkpoint_parent"
    assert tables["checkpoints"]["rows"][1]["related_key"] == ["2", "", "099"]
    assert tables["checkpoint_writes"]["rows"][0]["reason"] == "orphan_checkpoint_write"
    assert tables["agent_runtime_events"]["rows"][0]["reason"] == "missing_record_binding"
    assert tables["agent_publications"]["rows"][0]["reason"] == "missing_publication_reply"
    assert (
        tables["agent_publication_seen"]["rows"][0]["reason"]
        == "seen_above_publication_upper_bound"
    )
    _assert_row_conservation(tables, content)


def test_changed_source_refuses_to_replace_the_published_manifest(tmp_path: Path) -> None:
    original = _cut([_agent(1)])
    _, manifest, _ = _run(tmp_path, original)
    saved = manifest.read_bytes()
    with pytest.raises(SystemExit) as rejected:
        _run(tmp_path, _cut([_agent(1)], snapshot="cut-2"))
    assert rejected.value.code == 2
    assert manifest.read_bytes() == saved
    with pytest.raises(CutError, match="SHA-256 mismatch"):
        read_cut(original + b"\n", expected_sha256=sha256(original).hexdigest())


def test_bad_inventory_and_duplicate_rows_fail_closed(tmp_path: Path) -> None:
    original = _cut([_agent(1)])
    truncated = original.splitlines()[0]
    with pytest.raises(CutError, match="source count"):
        read_cut(truncated, expected_sha256=sha256(truncated).hexdigest())

    status, _, plan = _run(tmp_path, _cut([_agent(1), _agent(1)]))
    rows = plan["tables"]["agents"]["rows"]
    assert status == 1
    assert len(rows) == 2
    assert all(row["reason"] == "duplicate_source_key" for row in rows)
    assert rows[0]["sha256"] == rows[1]["sha256"]


class _ManifestIdentity(TypedDict):
    legacy_alias: int
    agent_uuid: str


class _SourceManifest(TypedDict):
    agents: list[_ManifestIdentity]


def test_offline_alias_payload_reuses_the_frozen_agent_identities(tmp_path: Path) -> None:
    cut = _cut([_agent(9), _agent(1)])
    content = tmp_path / "source.ndjson"
    _ = content.write_bytes(cut)
    digest = sha256(cut).hexdigest()
    stage = tmp_path / "out"
    assert (
        main(
            [
                str(content),
                "--sha256",
                digest,
                "--staging-dir",
                str(stage),
                "--legacy-alias-cluster",
                CLUSTER,
            ]
        )
        == 0
    )
    payload = (stage / "legacy-agent-aliases.json").read_bytes()
    signed = verify_legacy_aliases(
        cluster_trust(), payload, KEYS["operator"].sign(payload), expected_cut=digest
    )
    manifest = TypeAdapter(_SourceManifest).validate_json(
        (stage / "source-manifest.json").read_bytes()
    )
    assert signed.by_alias == {
        agent["legacy_alias"]: UUID(agent["agent_uuid"]) for agent in manifest["agents"]
    }


def _stop_after_manifest(source: Path, digest: str, stage: Path) -> None:
    _ = preflight(source, expected_sha256=digest, staging_dir=stage)
    os._exit(73)


def test_committed_manifest_survives_process_death(tmp_path: Path) -> None:
    content = _cut([_agent(1)])
    source = tmp_path / "source.ndjson"
    _ = source.write_bytes(content)
    stage = tmp_path / "staging"
    child = multiprocessing.get_context("spawn").Process(
        target=_stop_after_manifest, args=(source, sha256(content).hexdigest(), stage)
    )
    child.start()
    child.join(timeout=15)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == 73
    manifest = stage / "source-manifest.json"
    before = manifest.read_bytes()
    assert _run(tmp_path, content)[0] == 0
    assert manifest.read_bytes() == before


def test_invalid_legacy_publication_keeps_a_refused_disposition(tmp_path: Path) -> None:
    content = _cut([_agent(1), _publication(8, content="also inline", reference=_SOURCE_KEY)])
    status, _, plan = _run(tmp_path, content)
    table = plan["tables"]["agent_publications"]
    assert status == 1
    assert table["source_count"] == table["refused_count"] == 1
    assert table["rows"][0]["key"] == [8]
    assert table["rows"][0]["reason"] == "invalid_publication_representation"


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("source_key", ""),
        ("suggestions", ["repeated", "repeated"]),
        ("suggestions", ["directive", 2]),
        ("created_at", "2025-02-03T04:05:06"),
        ("created_at", None),
        ("created_at", "0001-01-01T00:00:00+01:00"),
        ("id", (1 << 63) - 1),
        ("id", 0),
        ("id", -7),
    ],
)
def test_unimportable_publication_is_a_refused_source_row(
    tmp_path: Path, column: str, value: object
) -> None:
    publication = _publication(7, content="legacy inline")
    publication["row"][column] = value
    content = _cut([_agent(1), publication])
    status, _, manifest = _run(tmp_path, content)
    expected = sha256(content.splitlines()[-1]).hexdigest()
    ledger = manifest["tables"]["agent_publications"]
    assert status == 1
    assert manifest["status"] == "refused"
    assert ledger["validated_count"] == 0
    assert ledger["refused_count"] == 1
    assert ledger["rows"][0]["key"] == [publication["row"]["id"]]
    assert ledger["rows"][0]["sha256"] == expected
    assert ledger["rows"][0]["status"] == "refused"
    if value == (1 << 63) - 1:
        assert ledger["rows"][0]["reason"] == "publication_id_exhausted"


def test_manifest_directory_sync_failure_is_retried_after_link(tmp_path: Path) -> None:
    content = _cut([_agent(1)])
    source = tmp_path / "source.ndjson"
    _ = source.write_bytes(content)
    staging = tmp_path / "staging"
    manifest = staging / "source-manifest.json"
    attempts: list[Path] = []

    def interrupted_fsync(path: Path) -> None:
        assert path == manifest
        assert json.loads(path.read_bytes())["status"] == "validated"
        attempts.append(path)
        if len(attempts) == 1:
            raise OSError(errno.EIO, "synthetic parent fsync failure")
        fsync_parent(path)

    digest = sha256(content).hexdigest()
    with pytest.raises(OSError, match="synthetic parent fsync failure"):
        _ = preflight(
            source, expected_sha256=digest, staging_dir=staging, sync_parent=interrupted_fsync
        )
    before = manifest.read_bytes()
    assert (
        preflight(
            source, expected_sha256=digest, staging_dir=staging, sync_parent=interrupted_fsync
        )
        is False
    )
    assert attempts == [manifest, manifest]
    assert manifest.read_bytes() == before


def test_preflight_preserves_the_last_extendable_publication_id(tmp_path: Path) -> None:
    publication_id = (1 << 63) - 2
    content = _cut([_agent(1), _publication(publication_id, content="legacy inline")])
    status, _, manifest = _run(tmp_path, content)
    assert status == 0
    assert manifest["agents"][0]["publication_upper_bound"] == publication_id
    assert manifest["tables"]["agent_publications"]["rows"][0]["key"] == [publication_id]


def _stage(
    tmp_path: Path,
    content: bytes,
    *,
    node: str = "test-node",
    cluster: str = "test-cluster",
    placement: list[str] | None = None,
) -> int:
    source = tmp_path / "source.ndjson"
    _ = source.write_bytes(content)
    return main(
        [
            str(source),
            "--sha256",
            sha256(content).hexdigest(),
            "--staging-dir",
            str(tmp_path / "staging"),
            "--stage-publications",
            "--cluster-id",
            cluster,
            "--local-node",
            node,
            *(placement or []),
        ]
    )


def _agent_db(tmp_path: Path, alias: int) -> tuple[Path, UUID]:
    manifest = json.loads((tmp_path / "staging/source-manifest.json").read_bytes())
    identity = next(row["agent_uuid"] for row in manifest["agents"] if row["legacy_alias"] == alias)
    return tmp_path / "staging/publication-stage/agents" / identity / "agent.db", UUID(identity)


def test_cli_stages_exact_ids_and_seen_and_replays(tmp_path: Path) -> None:
    content = _cut(
        [
            _agent(1),
            _agent(2),
            _pg_row(
                "runtime_record_bindings",
                binding_id=_BINDING,
                agent_id=1,
                epoch=0,
                session_id="synthetic",
            ),
            _event(),
            _publication(2, reference=_SOURCE_KEY),
            _publication(7, content="legacy inline", mode="sdk"),
            _publication(12),
            _publication(19, agent_id=2, content="other"),
            _pg_row("agent_publication_seen", agent_id=1, seen_id=3),
        ]
    )
    assert _stage(tmp_path, content) == 0
    receipt_path = tmp_path / "staging/publication-stage/receipt.json"
    pinned = receipt_path.read_bytes()
    assert _stage(tmp_path, content) == 0
    assert receipt_path.read_bytes() == pinned
    _assert_staged_ledgers(tmp_path)
    receipt = json.loads(pinned)
    assert [row["publication_count"] for row in receipt["agents"]] == [3, 1]
    assert receipt["agents"][1]["seen_source_sha256"] is None
    with pytest.raises(SystemExit) as rejected:
        _stage(tmp_path, content, node="different-node")
    assert rejected.value.code == 2


def _assert_staged_ledgers(tmp_path: Path) -> None:
    database, agent = _agent_db(tmp_path, 1)
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        ledger = read_publications(conn, limit=10)
        assert [row.id for row in ledger] == [2, 7, 12]
        assert ledger[0].runtime_source_key == bytes.fromhex(_SOURCE_KEY[2:])
        assert ledger[1].content == "legacy inline"
        assert ledger[2].content is None and ledger[2].runtime_source_key is None
        assert ledger[1].created_at.isoformat() == "2025-02-03T04:05:06.123456+00:00"
        assert read_state(conn).seen_id == 3
        assert read_state(conn).manual_unread_revision is None
        assert AgentAuthorityStore("test-cluster", agent, "test-node").read(conn).status is None
        assert (
            append_publication_content(
                conn, "allocator-probe", "synthetic", mode="sdk", created_at=ledger[1].created_at
            ).id
            == 13
        )
    other_db, _ = _agent_db(tmp_path, 2)
    with write_transaction(other_db, darwin=False, timeout_s=0) as conn:
        assert latest_publication_id(conn) == 19
        assert read_state(conn).seen_id == 0


def test_second_agent_sql_abort_rolls_back_batch_and_allows_rerun(tmp_path: Path) -> None:
    content = _cut(
        [
            _agent(1),
            _agent(2),
            _publication(1, content="first agent"),
            _publication(7, agent_id=2, content="first row"),
            _publication(12, agent_id=2),
        ]
    )
    _ = _run(tmp_path, content)
    database, _ = _agent_db(tmp_path, 2)
    database.parent.mkdir(parents=True)
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        ensure_publication_schema(conn)
        _ = conn.execute("""
            CREATE TRIGGER fixture_abort BEFORE INSERT ON agent_publications
            WHEN NEW.id = 12
            BEGIN
                SELECT RAISE(ABORT, 'synthetic second insert refused');
            END
        """)
    with pytest.raises(SystemExit) as rejected:
        _stage(tmp_path, content)
    assert rejected.value.code == 2
    assert not (tmp_path / "staging/publication-stage/receipt.json").exists()
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        assert read_publications(conn, limit=10) == []
        _ = conn.execute("DROP TRIGGER fixture_abort")
    first_db, _ = _agent_db(tmp_path, 1)
    with write_transaction(first_db, darwin=False, timeout_s=0) as conn:
        assert latest_publication_id(conn) == 1
    assert _stage(tmp_path, content) == 0
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        assert [row.id for row in read_publications(conn, limit=10)] == [7, 12]


def test_seen_refusal_rolls_back_publications(tmp_path: Path) -> None:
    content = _cut(
        [
            _agent(1),
            _publication(7, content="legacy body"),
            _pg_row("agent_publication_seen", agent_id=1, seen_id=3),
        ]
    )
    _ = _run(tmp_path, content)
    database, _ = _agent_db(tmp_path, 1)
    database.parent.mkdir(parents=True)
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        ensure_publication_schema(conn)
        import_seen_position(conn, seen_id=0, latest_delivery_id=latest_publication_id)
    with pytest.raises(SystemExit) as rejected:
        _stage(tmp_path, content)
    assert rejected.value.code == 2
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        assert read_publications(conn, limit=10) == []
        assert read_state(conn).seen_id == 0


def test_refused_cut_cannot_create_the_publication_stage(tmp_path: Path) -> None:
    content = _cut([_agent(1), _publication((1 << 63) - 1, content="legacy inline")])
    assert _stage(tmp_path, content) == 1
    assert (tmp_path / "staging/source-manifest.json").exists()
    assert not (tmp_path / "staging/publication-stage").exists()


def test_staged_empty_ledger_has_zero_seen_and_no_manual_marker(tmp_path: Path) -> None:
    assert _stage(tmp_path, _cut([_agent(1)])) == 0
    database, _ = _agent_db(tmp_path, 1)
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        assert read_publications(conn, limit=1) == []
        assert latest_publication_id(conn) == 0
        assert read_state(conn).seen_id == 0
        assert read_state(conn).manual_unread_revision is None


def _write_signed_pair(path: Path, payload: bytes, signature: bytes) -> None:
    _ = path.with_suffix(".json").write_bytes(payload)
    _ = path.with_suffix(".sig").write_bytes(signature)


def _placement_fixture(
    tmp_path: Path, content: bytes, *, fault: str = ""
) -> tuple[list[str], ClusterTrust]:
    source_digest = sha256(content).hexdigest()
    _, _, preflight = _run(tmp_path, content, staging="identity-preview")
    agent = UUID(preflight["agents"][0]["agent_uuid"])
    evidence = tmp_path / "evidence"
    membership = evidence / "membership"
    membership.mkdir(parents=True)
    (evidence / "origins").mkdir()
    genesis = signed_membership()
    initial = verify_document(genesis).revision
    current = signed_membership(version=2, previous=initial)
    trust = verify_document(current, held=initial)
    supplied = current
    if fault == "membership_head":
        supplied = signed_membership(version=2, previous=initial, revoked=frozenset({"air"}))
    _write_signed_pair(membership / "1", genesis.signing_bytes(), genesis.signature)
    _write_signed_pair(membership / "2", supplied.signing_bytes(), supplied.signature)
    owner = "air" if fault == "owner" else "mini"
    kind = LinkKind.BIRTH if fault == "kind" else LinkKind.ORIGIN
    origin = signed_link(
        index=0,
        host=owner,
        kind=kind,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT if fault == "uuid" else agent,
    )
    signature = b"x" * 64 if fault == "signature" else origin.signature
    _write_signed_pair(evidence / "origins" / str(agent), origin.signing_bytes(), signature)
    plan = tmp_path / "reviewed-placement.json"
    keys: dict[str, object] = {
        "version": 1,
        "source_sha256": source_digest,
        "cluster_id": CLUSTER,
        "operator_public_key": public_key(KEYS["operator"]).hex(),
        "genesis_digest": initial.digest,
        "membership_version": trust.revision.version,
        "membership_digest": trust.revision.digest,
        # domain-owner-ok: frozen legacy cutover placement plan JSON schema test
        "owners": [{"alias": 9 if fault == "alias" else 1, "owner_node": "mini"}],
    }
    raw = json.dumps(keys).encode()
    _ = plan.write_bytes(raw)
    pinned = "0" * 64 if fault == "plan_digest" else sha256(raw).hexdigest()
    return ["--placement-input", str(plan), pinned, str(evidence)], trust


def test_signed_origin_is_replayed_without_granting_write_authority(tmp_path: Path) -> None:
    content = _cut([_agent(1), _publication(7, content="legacy reply")])
    placement, _ = _placement_fixture(tmp_path, content)
    assert _stage(tmp_path, content, node="mini", cluster=CLUSTER, placement=placement) == 0
    database, agent = _agent_db(tmp_path, 1)
    store = AgentAuthorityStore(CLUSTER, agent, "mini")
    receipt = tmp_path / "staging/publication-stage/receipt.json"
    before = receipt.read_bytes()
    evidence_path = tmp_path / "evidence/origins" / str(agent)
    payload = evidence_path.with_suffix(".json").read_bytes()
    signature = evidence_path.with_suffix(".sig").read_bytes()
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        state, chain = store.read_placement_evidence(conn)
        assert state.status is AuthorityStatus.RELINQUISHED
        assert not state.writable
        assert chain[0].generation == 0
        assert (chain[0].signing_bytes(), chain[0].signature) == (payload, signature)
        assert latest_publication_id(conn) == 7
    assert _stage(tmp_path, content, node="mini", cluster=CLUSTER, placement=placement) == 0
    assert receipt.read_bytes() == before
    assert (
        json.loads(before)["agents"][0]["origin_evidence_sha256"]
        == sha256(payload + signature).hexdigest()
    )


@pytest.mark.parametrize(
    "fault", ["alias", "owner", "uuid", "kind", "signature", "plan_digest", "membership_head"]
)
def test_origin_preflight_rejects_before_creating_target(tmp_path: Path, fault: str) -> None:
    content = _cut([_agent(1)])
    placement, _ = _placement_fixture(tmp_path, content, fault=fault)
    with pytest.raises(SystemExit) as rejected:
        _stage(tmp_path, content, node="mini", cluster=CLUSTER, placement=placement)
    assert rejected.value.code == 2
    assert not (tmp_path / "staging").exists()


@pytest.mark.parametrize("status", [AuthorityStatus.ACTIVE, AuthorityStatus.FROZEN])
def test_origin_retry_preserves_existing_authority(tmp_path: Path, status: AuthorityStatus) -> None:
    content = _cut([_agent(1)])
    placement, trust = _placement_fixture(tmp_path, content)
    assert _stage(tmp_path, content, node="mini", cluster=CLUSTER, placement=placement) == 0
    database, agent = _agent_db(tmp_path, 1)
    store = AgentAuthorityStore(CLUSTER, agent, "mini")
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        _, chain = store.read_placement_evidence(conn)
        store.activate(conn, trust=trust, chain=chain)
        if status is AuthorityStatus.FROZEN:
            store.freeze_for_transfer(conn)
    with pytest.raises(SystemExit) as rejected:
        _stage(tmp_path, content, node="mini", cluster=CLUSTER, placement=placement)
    assert rejected.value.code == 2
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        assert store.read(conn).status is status


def test_seen_conflict_rolls_back_the_signed_origin(tmp_path: Path) -> None:
    content = _cut(
        [
            _agent(1),
            _publication(7, content="legacy reply"),
            _pg_row("agent_publication_seen", agent_id=1, seen_id=3),
        ]
    )
    placement, _ = _placement_fixture(tmp_path, content)
    _ = _run(tmp_path, content)
    database, _ = _agent_db(tmp_path, 1)
    database.parent.mkdir(parents=True)
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        ensure_publication_schema(conn)
        import_seen_position(conn, seen_id=0, latest_delivery_id=latest_publication_id)
    with pytest.raises(SystemExit) as rejected:
        _stage(tmp_path, content, node="mini", cluster=CLUSTER, placement=placement)
    assert rejected.value.code == 2
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        assert (
            conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'placement_link'").fetchone()
            is None
        )
        assert latest_publication_id(conn) == 0
    assert not (tmp_path / "staging/publication-stage/receipt.json").exists()


@pytest.mark.parametrize(
    ("key", "duplicate_value", "valid_value"),
    # domain-owner-ok: frozen legacy cutover placement plan JSON schema test
    [("membership_version", 1, 2), ("owner_node", "air", "mini")],
)
def test_origin_plan_rejects_matching_hash_with_duplicate_key(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    key: str,
    duplicate_value: int | str,
    valid_value: int | str,
) -> None:
    content = _cut([_agent(1)])
    placement, _ = _placement_fixture(tmp_path, content)
    plan_path = Path(placement[1])
    original = plan_path.read_bytes()
    field = f"{json.dumps(key)}: {json.dumps(valid_value)}".encode()
    extra = f"{json.dumps(key)}: {json.dumps(duplicate_value)}, ".encode()
    assert original.count(field) == 1
    ambiguous = original.replace(field, extra + field, 1)
    _ = plan_path.write_bytes(ambiguous)
    placement[2] = sha256(ambiguous).hexdigest()
    with pytest.raises(SystemExit) as rejected:
        _stage(tmp_path, content, node="mini", cluster=CLUSTER, placement=placement)
    assert rejected.value.code == 2
    assert f"duplicate JSON key {key!r}" in capsys.readouterr().err
    assert not (tmp_path / "staging").exists()
