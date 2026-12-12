from __future__ import annotations

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Any, TypedDict
from uuid import UUID

from base.cluster.authority.peer_contract.placement import LinkKind
from base.cluster.authority.peer_contract.tests.signing import (
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_link,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import OPERATOR, ClusterTrust
from scripts.data_plane_ops.authority_conversion.__main__ import main

_TABLES: tuple[str, ...] = (
    "agents",
    "agent_publications",
    "agent_publication_seen",
    "checkpoints",
    "checkpoint_writes",
    "runtime_record_bindings",
    "agent_runtime_events",
)


class SourceRow(TypedDict):
    table: str
    row: dict[str, object]


def pg_row(table: str, **values: object) -> SourceRow:
    return {"table": table, "row": values}


def cut(
    rows: list[SourceRow],
    *,
    snapshot: str = "cut-1",
    watermarks: bool = False,
    native: bool = False,
) -> bytes:
    counts = dict.fromkeys(_TABLES, 0)
    if watermarks:
        counts["runtime_source_watermarks"] = 0
    if native:
        counts["checkpoint_blobs"] = 0
    counts.update(Counter(record["table"] for record in rows))

    header = {
        "version": 1,
        "source_namespace": "a7cfeee4-7d81-47e5-9277-eab4916629bc",
        "snapshot": snapshot,
        "counts": counts,
    }
    return "".join(f"{json.dumps(line)}\n" for line in (header, *rows)).encode()


def preflight(
    tmp_path: Path, content: bytes, *, staging: str = "staging"
) -> tuple[int, Path, dict[str, Any]]:
    src = tmp_path / "source.ndjson"
    src.write_bytes(content)
    out = tmp_path / staging
    code = main([str(src), "--sha256", sha256(content).hexdigest(), "--staging-dir", str(out)])
    manifest = out / "source-manifest.json"
    return code, manifest, json.loads(manifest.read_bytes())


def stage(
    tmp_path: Path,
    content: bytes,
    *,
    node: str = "test-node",
    cluster: str = "test-cluster",
    placement: list[str] | None = None,
    claude_records: Path | None = None,
    native: bool = False,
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
            *([] if claude_records is None else ["--claude-records", str(claude_records)]),
            *(["--stage-native-checkpoints"] if native else []),
        ]
    )


def agent_db(tmp_path: Path, alias: int) -> tuple[Path, UUID]:
    manifest = json.loads((tmp_path / "staging/source-manifest.json").read_bytes())
    identity = next(row["agent_uuid"] for row in manifest["agents"] if row["legacy_alias"] == alias)
    return tmp_path / "staging/publication-stage/agents" / identity / "agent.db", UUID(identity)


def _write_signed_pair(path: Path, payload: bytes, signature: bytes) -> None:
    _ = path.with_suffix(".json").write_bytes(payload)
    _ = path.with_suffix(".sig").write_bytes(signature)


def placement_fixture(
    tmp_path: Path, content: bytes, *, fault: str = ""
) -> tuple[list[str], ClusterTrust]:
    source_digest = sha256(content).hexdigest()
    _, _, manifest = preflight(tmp_path, content, staging="identity-preview")
    agent = UUID(manifest["agents"][0]["agent_uuid"])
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
        owner=owner,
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
        "owners": [{"alias": 9 if fault == "alias" else 1, "owner_node": "mini"}],
    }
    raw = json.dumps(keys).encode()
    _ = plan.write_bytes(raw)
    pinned = "0" * 64 if fault == "plan_digest" else sha256(raw).hexdigest()
    return ["--placement-input", str(plan), pinned, str(evidence)], trust
