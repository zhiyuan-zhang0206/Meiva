from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from hashlib import sha256
from re import fullmatch
from typing import Literal

from base.agents.incarnation.identity import AgentIdentity, build_agent_uuid
from base.api_contracts.user_delivery import PublishMessage, UserDeliveryMode
from scripts.data_plane_ops.authority_conversion.references import (
    Rejection,
    checkpoint_rejections,
    event_rejection,
    index_rows,
)
from scripts.data_plane_ops.authority_conversion.source import CutError, FrozenCut, Row, RowKey

type PublicationForm = Literal["reference", "inline", "absent"]

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _identity(cut: FrozenCut, row: Row) -> AgentIdentity:
    created = datetime.fromisoformat(row.text("created_at"))
    if created.utcoffset() is None:
        raise CutError(f"{row.table} {row.key}: created_at lacks a timezone")
    elapsed = created - _EPOCH
    timestamp_ms = (elapsed.days * 86400 + elapsed.seconds) * 1000 + elapsed.microseconds // 1000
    entropy = sha256(
        b"meiva:legacy-agent-uuid:v1\0" + cut.source_namespace.bytes + row.agent_id.to_bytes(8)
    ).digest()[:10]
    return AgentIdentity(
        build_agent_uuid(timestamp_ms=timestamp_ms, random_bytes=entropy), row.agent_id
    )


def _publication_form(row: Row) -> PublicationForm:
    mode = UserDeliveryMode(row.text("mode"))
    message = PublishMessage.model_validate(
        {"content": row.value("content"), "suggestions": row.value("suggestions")},
        strict=True,
    )
    created_at = datetime.fromisoformat(row.text("created_at"))
    publication_id = row.integer("id", minimum=1)
    if (
        not row.text("source_key")
        or created_at.utcoffset() is None
        or publication_id == (1 << 63) - 1
    ):
        raise CutError(f"{row.table} {row.key}: invalid publication key, date or extendable id")
    reference = row.nullable_text("runtime_source_key")
    if reference is not None:
        if (
            message.content is not None
            or mode is UserDeliveryMode.SDK
            or fullmatch(r"\\x[0-9a-f]{64}", reference) is None
        ):
            raise CutError(f"{row.table} {row.key}: invalid reference publication")
        return "reference"
    return "inline" if message.content is not None else "absent"


def _digest_set(digests: list[str]) -> str:
    return sha256("".join(sorted(digests)).encode("ascii")).hexdigest()


def _table_report(
    source_count: int,
    rows: list[Row],
    rejections: dict[RowKey, Rejection],
) -> dict[str, object]:
    validated: list[str] = []
    refused: list[str] = []
    entries: list[dict[str, object]] = []
    for row in sorted(rows, key=lambda item: (item.key, item.digest)):
        entry: dict[str, object] = {"key": row.key, "sha256": row.digest, "agent_id": row.agent_id}
        rejection = rejections.get(row.key)
        if rejection is None:
            validated.append(row.digest)
            entry["status"] = "validated"
        else:
            refused.append(row.digest)
            entry.update(
                status="refused", reason=rejection.reason, related_key=rejection.related_key
            )
        entries.append(entry)
    source = [row.digest for row in rows]
    if Counter(source) != Counter(validated + refused):
        raise CutError("source rows do not match validation dispositions")
    return {
        "source_count": source_count,
        "source_sha256": _digest_set(source),
        "validated_count": len(validated),
        "validated_sha256": _digest_set(validated),
        "refused_count": len(refused),
        "refused_sha256": _digest_set(refused),
        "rows": entries,
    }


def _eligible_replies(rows: list[Row], rejections: dict[RowKey, Rejection]) -> set[tuple[int, str]]:
    return {
        (row.agent_id, row.text("source_key"))
        for row in rows
        if row.key not in rejections
        and row.text("kind") == "reply"
        and row.value("visible") is True
        and row.text("provenance") in ("provider", "native")
        and (row.value("binding_id") is not None or row.value("checkpoint_id") is not None)
    }


def _resolve_publications(
    rows: list[Row],
    events: list[Row],
    rejected_events: dict[RowKey, Rejection],
    rejections: dict[RowKey, Rejection],
) -> dict[int, list[dict[str, object]]]:
    replies = _eligible_replies(events, rejected_events)
    source_keys = Counter(
        (row.agent_id, key) for row in rows if isinstance(key := row.values.get("source_key"), str)
    )
    result: dict[int, list[dict[str, object]]] = defaultdict(list)
    for row in sorted(rows, key=lambda item: item.key):
        try:
            form = _publication_form(row)
        except ValueError:
            _ = rejections.setdefault(row.key, Rejection("invalid_publication_representation"))
            continue
        source_key = row.text("source_key")
        if source_keys[row.agent_id, source_key] > 1:
            _ = rejections.setdefault(row.key, Rejection("duplicate_publication_source_key"))
        elif (
            form == "reference"
            and (row.agent_id, row.nullable_text("runtime_source_key")) not in replies
        ):
            _ = rejections.setdefault(row.key, Rejection("missing_publication_reply"))
        if row.key not in rejections:
            result[row.agent_id].append(
                {
                    "id": row.integer("id", minimum=1),
                    "source_key": source_key,
                    "mode": row.text("mode"),
                    "representation": form,
                }
            )
    return result


def _source_rejections(
    tables: dict[str, list[Row]], identities: dict[int, AgentIdentity]
) -> dict[str, dict[RowKey, Rejection]]:
    rejections: dict[str, dict[RowKey, Rejection]] = defaultdict(dict)
    checkpoints = index_rows(tables["checkpoints"])
    bindings = index_rows(tables["runtime_record_bindings"])
    for table, rows in tables.items():
        duplicates = Counter(row.key for row in rows)
        for row in rows:
            if duplicates[row.key] > 1:
                rejections[table][row.key] = Rejection("duplicate_source_key")
            elif row.agent_id not in identities:
                rejections[table][row.key] = Rejection("missing_agent")

    for key, rejection in checkpoint_rejections(tables["checkpoints"]).items():
        _ = rejections["checkpoints"].setdefault(key, rejection)
    for row in tables["checkpoint_writes"]:
        if row.key[:3] not in checkpoints:
            _ = rejections[row.table].setdefault(
                row.key, Rejection("orphan_checkpoint_write", row.key[:3])
            )
    for row in tables["agent_runtime_events"]:
        rejection = event_rejection(row, bindings=bindings, checkpoints=checkpoints)
        if rejection is not None:
            _ = rejections[row.table].setdefault(row.key, rejection)
    return rejections


def plan_manifest(cut: FrozenCut) -> tuple[bytes, bool]:
    tables: dict[str, list[Row]] = {table: [] for table in cut.counts}
    for row in cut.rows:
        tables[row.table].append(row)
    identities = {row.agent_id: _identity(cut, row) for row in tables["agents"]}
    if len({identity.agent_uuid for identity in identities.values()}) != len(identities):
        raise CutError("agent UUID collision")
    rejections = _source_rejections(tables, identities)
    publications = _resolve_publications(
        tables["agent_publications"],
        tables["agent_runtime_events"],
        rejections["agent_runtime_events"],
        rejections["agent_publications"],
    )

    upper_bounds: dict[int, int] = defaultdict(int)
    for row in tables["agent_publications"]:
        upper_bounds[row.agent_id] = max(
            upper_bounds[row.agent_id], row.integer("id", minimum=-(1 << 63))
        )
    seen_positions: dict[int, int] = {}
    for row in tables["agent_publication_seen"]:
        seen = row.integer("seen_id", minimum=0)
        if seen > upper_bounds[row.agent_id]:
            _ = rejections[row.table].setdefault(
                row.key, Rejection("seen_above_publication_upper_bound")
            )
        if row.key not in rejections[row.table]:
            seen_positions[row.agent_id] = seen

    refused = any(rejections.values())
    birth_dates = {row.agent_id: row.text("created_at") for row in tables["agents"]}
    agents = [
        {
            "legacy_alias": identity.display_id,
            "agent_uuid": str(identity.agent_uuid),
            "created_at": birth_dates[alias],
            "publication_upper_bound": upper_bounds[alias],
            "publications": publications[alias],
            "seen_id": seen_positions.get(alias),
        }
        for alias, identity in sorted(identities.items())
    ]
    manifest = {
        "version": 1,
        "stage": "source_preflight",
        "status": "refused" if refused else "validated",
        "source_namespace": str(cut.source_namespace),
        "snapshot": cut.snapshot,
        "source_sha256": cut.sha256,
        "agents": agents,
        "tables": {
            table: _table_report(cut.counts[table], rows, rejections[table])
            for table, rows in tables.items()
        },
    }
    return (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode(), refused
