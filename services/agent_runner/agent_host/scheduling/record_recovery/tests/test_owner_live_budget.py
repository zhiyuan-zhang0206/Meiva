from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

from base.native_process.runtime_incarnation import RuntimeIncarnation, RuntimeWriteLease
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    FileBatch,
    SourceCut,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    TIMING,
    PreparedSource,
    RecoveryBinding,
    SourceWatermark,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery


@dataclass
class _FakeStore:
    remaining_batches: int
    seal_delay_s: float
    inflight_cancelled: bool = False
    sealed_batches: int = 0

    async def seal(
        self,
        incarnation: RuntimeIncarnation,
        source: PreparedSource,
        seal_id: UUID,
        *,
        reduce: object,
        settled: object,
    ) -> bool:
        del incarnation, source, seal_id, reduce, settled
        try:
            await asyncio.sleep(self.seal_delay_s)
        except asyncio.CancelledError:
            self.inflight_cancelled = True
            raise
        self.sealed_batches += 1
        self.remaining_batches -= 1
        return True


@dataclass
class _FakeScanner:
    store: _FakeStore
    locator: str
    binding_id: UUID = field(default_factory=uuid4)

    def note_seal_result(self, prepared: PreparedSource, error: Exception | None = None) -> None:
        del prepared, error

    async def prepare(
        self,
        incarnation: RuntimeIncarnation,
        machine: str,
        *,
        epoch: int | None = None,
        frozen: object = None,
    ) -> list[PreparedSource]:
        del incarnation, machine, frozen
        if self.store.remaining_batches <= 0:
            return []
        binding = RecoveryBinding(
            binding_id=self.binding_id,
            agent_id=2697,
            epoch=epoch or 1,
            machine="company-mini",
            harness="antigravity",
            session_id="sess-2697",
            process_generation=1,
            placement_revision=1,
            state="active",
            revision=1,
        )
        watermark = SourceWatermark(
            binding_id=self.binding_id,
            source_kind=TIMING,
            source_identity="timing",
            locator=self.locator,
            record_revision="rev-1",
            epoch_start=0,
            legacy_settled_cut=0,
            handoff_end=0,
            range_end=None,
            complete_position=self.store.sealed_batches,
            ordinal=self.store.sealed_batches,
            anchor_digest="",
            pending_refs=[],
            settled_keys=[],
            seal_id=None,
            observation=f"obs-{self.store.sealed_batches}",
            start_anchor_digest="",
            handoff_anchor_digest="",
            end_anchor_digest=None,
        )
        batch = FileBatch(
            cut=SourceCut(self.store.sealed_batches + 1, self.store.sealed_batches + 1, ""),
            candidates=(),
            more=self.store.remaining_batches > 1,
            stamp=None,
        )
        return [
            PreparedSource(
                binding=binding,
                watermark=watermark,
                batch=batch,
                observation=f"obs-{self.store.sealed_batches + 1}",
            )
        ]


async def test_seal_live_yields_cleanly_at_soft_budget_without_cancelling_inflight_transaction(
    tmp_path: Path,
) -> None:
    store = _FakeStore(remaining_batches=6, seal_delay_s=0.03)
    scanner = _FakeScanner(store=store, locator=str(tmp_path / "meiva-thinking-timing.json"))

    async def _noop_reduce(*_args: object) -> tuple[str, ...]:
        return ()

    owner = OwnerRecordRecovery(
        scanner=cast(RecordRecovery, scanner),
        reduce=_noop_reduce,
        new_seal_id=uuid4,
    )
    incarnation = RuntimeIncarnation(
        agent_id=2697,
        generation=uuid4(),
        owner=uuid4(),
        write_lease=RuntimeWriteLease(
            id=uuid4(),
            machine="company-mini",
            harness="antigravity",
            epoch=1,
            session_id="sess-2697",
            activation_version=1,
        ),
    )

    done = await owner.seal_live(
        incarnation,
        "company-mini",
        lambda _ids: None,
        soft_budget_seconds=0.05,
    )
    assert not done
    assert 1 <= store.sealed_batches < 6
    assert not store.inflight_cancelled

    ticks = 0
    while not done and ticks < 10:
        done = await owner.seal_live(
            incarnation,
            "company-mini",
            lambda _ids: None,
            soft_budget_seconds=0.05,
        )
        ticks += 1

    assert done
    assert store.sealed_batches == 6
    assert not store.inflight_cancelled
    assert ZERO_CUT.position == 0
