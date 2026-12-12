from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from re import fullmatch
from uuid import UUID

from base.agents.history.runtime_locators import MAX_BODY_BATCH, RecordBodyBatch, RecordBodyLocator
from base.agents.runtime_events.model import wire_key
from base.agents.runtime_events.provider_binding import StoredBinding, verify_record_binding
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES
from scripts.data_plane_ops.authority_conversion.plan import RowRejections, identity_for_row
from scripts.data_plane_ops.authority_conversion.references import Rejection
from scripts.data_plane_ops.authority_conversion.source import CutError, FrozenCut, Row, RowKey


@dataclass(frozen=True, slots=True)
class ProviderImport:
    binding: StoredBinding
    binding_digest: str
    watermark_digest: str
    event_digests: tuple[str, ...]


def _bytea_digest(row: Row, column: str) -> bytes:
    value = row.text(column)
    if fullmatch(r"\\x[0-9a-f]{64}", value) is None:
        raise CutError(f"{row.table} {row.key}: invalid {column}")
    return bytes.fromhex(value[2:])


def _locator(row: Row, binding: Row) -> RecordBodyLocator:
    if (
        row.value("record_body_unavailable") is not False
        or row.value("checkpoint_id") is not None
        or row.agent_id != binding.agent_id
        or row.integer("epoch", minimum=0) != binding.integer("epoch", minimum=0)
    ):
        raise CutError("event cannot be verified in this binding")
    return RecordBodyLocator(
        seq=str(row.integer("seq", minimum=1)),
        source_key=wire_key(_bytea_digest(row, "source_key")),
        start=row.integer("start_pos", minimum=0),
        end=row.integer("end_pos", minimum=0),
        block=row.integer("block_pos", minimum=0),
        anchor=_bytea_digest(row, "anchor_digest").hex(),
    )


def _batch(binding: Row, watermark: Row, locators: list[RecordBodyLocator]) -> StoredBinding:
    _ = UUID(watermark.text("seal_id"))
    start_anchor = watermark.text("start_anchor_digest")
    if fullmatch(r"[0-9a-f]{64}", start_anchor) is None:
        raise CutError("watermark lacks a valid start anchor")
    batch = RecordBodyBatch(
        wire_version=1,
        agent_id=binding.agent_id,
        epoch=binding.integer("epoch", minimum=0),
        harness="claude_code",
        session_id=binding.text("session_id"),
        binding_id=UUID(binding.text("binding_id")),
        binding_revision=binding.integer("revision", minimum=0),
        placement_revision=binding.integer("placement_revision", minimum=0),
        record_revision=watermark.text("record_revision"),
        floor=watermark.integer("epoch_start", minimum=0),
        sealed_end=watermark.integer("complete_position", minimum=0),
        seal_anchor=watermark.text("anchor_digest"),
        locators=tuple(sorted(locators, key=lambda locator: (locator.start, locator.seq))),
    )
    return StoredBinding(batch, start_anchor)


def _copy_root(root: Path, agent: UUID) -> Path:
    directory = root / str(agent)
    for candidate in (root, directory, directory / "claude", directory / "workspace"):
        if candidate.is_symlink() or not candidate.is_dir():
            raise CutError("provider staging needs real per-agent claude and workspace directories")
    return directory


def _collect_locators(
    binding: Row, events: list[Row], failures: RowRejections
) -> list[RecordBodyLocator]:
    locators: list[RecordBodyLocator] = []
    for event in events:
        try:
            locators.append(_locator(event, binding))
        except ValueError:
            failures[event.table][event.key] = Rejection("invalid_provider_locator", binding.key)
    return locators


def _verified(
    binding: Row,
    watermark: Row,
    events: list[Row],
    *,
    root: Path,
    agent: UUID,
    failures: RowRejections,
) -> ProviderImport | Rejection:
    harness = binding.values.get("harness")
    if not isinstance(harness, str):
        return Rejection("invalid_provider_binding_evidence")
    if harness != "claude_code":
        return Rejection("unsupported_provider_harness")
    if not events or len(events) > MAX_BODY_BATCH:
        return Rejection("provider_binding_requires_complete_single_batch")
    locators = _collect_locators(binding, events, failures)
    if len(locators) != len(events):
        return Rejection("incomplete_provider_locators")
    try:
        wanted = _batch(binding, watermark, locators)
    except ValueError:
        return Rejection("invalid_provider_binding_evidence", watermark.key)
    batch = wanted.batch
    if batch.sealed_end - max(0, batch.floor - 1) > MAX_BLOCK_BYTES:
        return Rejection("provider_binding_sealed_extent_over_budget", watermark.key)
    try:
        directory = _copy_root(root, agent)
    except CutError:
        return Rejection("provider_staging_copy_unavailable")
    result = verify_record_binding(
        directory / "claude", directory / "workspace", wanted, max_bytes=MAX_BLOCK_BYTES
    )
    if not result.ok:
        for failure in result.failures:
            if failure.seq is not None:
                failures["agent_runtime_events"][(binding.agent_id, int(failure.seq))] = Rejection(
                    f"provider_record_{failure.reason}", binding.key
                )
        return Rejection(f"provider_record_{result.failures[0].reason}", watermark.key)
    return ProviderImport(
        wanted, binding.digest, watermark.digest, tuple(row.digest for row in events)
    )


def _events_by_binding(cut: FrozenCut) -> dict[RowKey, list[Row]]:
    events: dict[RowKey, list[Row]] = defaultdict(list)
    for row in cut.rows:
        if row.table == "agent_runtime_events" and (binding := row.nullable_text("binding_id")):
            events[(str(UUID(binding)),)].append(row)
    return events


def prepare_providers(
    cut: FrozenCut, *, root: Path
) -> tuple[dict[int, list[ProviderImport]], RowRejections]:
    if "runtime_source_watermarks" not in cut.counts:
        raise CutError("provider staging requires a frozen runtime_source_watermarks inventory")

    failures: RowRejections = defaultdict(dict)
    agents = {
        row.agent_id: identity_for_row(cut, row).agent_uuid
        for row in cut.rows
        if row.table == "agents"
    }
    watermarks = {
        row.key[:1]: row
        for row in cut.rows
        if row.table == "runtime_source_watermarks" and row.key[1] == "record"
    }
    events = _events_by_binding(cut)
    accepted: dict[int, list[ProviderImport]] = defaultdict(list)
    bindings = sorted(
        (row for row in cut.rows if row.table == "runtime_record_bindings"), key=lambda row: row.key
    )
    for row in bindings:
        group = sorted(events[row.key], key=lambda event: event.key)
        watermark = watermarks.get(row.key)
        outcome: ProviderImport | Rejection = Rejection("missing_provider_watermark")
        if watermark is not None:
            outcome = _verified(
                row, watermark, group, root=root, agent=agents[row.agent_id], failures=failures
            )
        if isinstance(outcome, ProviderImport):
            accepted[row.agent_id].append(outcome)
        else:
            failures[row.table][row.key] = outcome
            for event in group:
                _ = failures[event.table].setdefault(
                    event.key, Rejection("provider_binding_refused", row.key)
                )
    return accepted, failures
