from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from agent.db import ClaimedInbound
from agent.preparation.inbound import is_human_wake_item
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import recorded_input_key, row_input_key
from base.lm.harness.engine import TurnEngine
from base.lm.harness.session.evidence.model import (
    AbsentInSealedSegment,
    ConfirmedOutput,
    OutputEvidence,
)
from base.log import logger

from .harness_foreground import (
    RESUME_AFTER_RESTART,
    HaltedInputs,
    HaltedSettlement,
    Handed,
    Reconciled,
    group_handed_rows,
    partition_halted_inputs,
    split_reconciled_for_halt,
)
from .harness_inbox import (
    CONTINUATION_FIELD,
    RESERVATION_FIELD,
    CommitNotification,
    apply_reconciled,
    claimed_deliverable,
    commit_reconciled,
    defer_reconciliation,
    is_deferred,
    is_passive,
    mark_unconfirmed,
    reconcile_handed,
    requeue_handed,
    reserve_continuation,
    settle_halted_turn,
)


@dataclass(frozen=True, slots=True)
class RecoveryAdoption:
    keep: tuple[Handed, ...] = ()
    resume: tuple[Handed, str] | None = None
    stdin_continuation: bool = False


@dataclass(frozen=True, slots=True)
class RecoveryEvidence:
    output: Callable[[Sequence[str]], Awaitable[dict[str, OutputEvidence]]] | None
    legacy_output: Callable[[Sequence[str]], Awaitable[frozenset[str]]] | None


@dataclass(frozen=True, slots=True)
class HaltedAttempt:
    committed: tuple[Handed, ...]
    taken_back: tuple[Handed, ...]
    unsettled: tuple[Handed, ...]
    reason: str
    record_breaker: bool


@dataclass(frozen=True, slots=True)
class DeliveryRecovery:
    ctx: MeivaContext
    agent_id: int
    bridge: TurnEngine
    on_commit: CommitNotification
    direct: bool
    evidence: RecoveryEvidence

    async def _reconcile_retired(self, unsettled: Sequence[Handed]) -> Reconciled | None:
        try:
            await self.bridge.retire(reason="inputs handed to a failed run need reconciling")
        except Exception:
            logger.opt(exception=True).warning(
                "could not retire the harness session before reconciling its inputs",
                event="harness_reconcile_failed",
                agent_id=self.agent_id,
                keys=[item.key for item in unsettled],
                where="retire",
            )
            return None
        return await reconcile_handed(self.bridge, self.agent_id, unsettled, where="after_failure")

    async def _apply(self, plan: Reconciled) -> list[int]:
        return await apply_reconciled(
            self.ctx, self.agent_id, plan, self.on_commit, direct=self.direct
        )

    async def retire_unconfirmed(self, unsettled: Sequence[Handed]) -> list[int]:
        if not unsettled:
            return []
        try:
            plan = await self._reconcile_retired(unsettled)
        except Exception:
            logger.opt(exception=True).warning(
                "could not read the harness's record; the inputs stay claimed",
                event="harness_reconcile_failed",
                agent_id=self.agent_id,
                keys=[item.key for item in unsettled],
                where="after_failure",
            )
            return []
        if plan is not None:
            return await self._apply(plan)
        if self.direct:
            await defer_reconciliation(self.ctx, self.agent_id, unsettled)
            return []
        return await mark_unconfirmed(self.ctx, self.agent_id, unsettled, self.on_commit)

    async def _halt_inputs(self, attempt: HaltedAttempt) -> HaltedInputs:
        plan = None
        if attempt.unsettled:
            try:
                plan = await self._reconcile_retired(attempt.unsettled)
            except Exception:
                logger.opt(exception=True).warning(
                    "could not read the harness record for a halted turn",
                    event="harness_reconcile_failed",
                    agent_id=self.agent_id,
                    where="after_halted_turn",
                    keys=[item.key for item in attempt.unsettled],
                )
        record, absent = split_reconciled_for_halt(attempt.unsettled, plan)
        keys = list(dict.fromkeys(item.key for item in (*attempt.committed, *record)))
        output = self.evidence.output
        if output is not None:
            return await self._sealed_halt(attempt, record, absent, await output(keys))
        legacy = self.evidence.legacy_output
        confirmed = await legacy(keys) if keys and legacy is not None else frozenset[str]()
        return partition_halted_inputs(
            attempt.committed, attempt.taken_back, record, absent, confirmed
        )

    async def _sealed_halt(
        self,
        attempt: HaltedAttempt,
        record: Sequence[Handed],
        absent: Sequence[Handed],
        evidence: dict[str, OutputEvidence],
    ) -> HaltedInputs:
        confirmed = frozenset(
            key for key, proof in evidence.items() if isinstance(proof, ConfirmedOutput)
        )
        sealed = confirmed | {
            key for key, proof in evidence.items() if isinstance(proof, AbsentInSealedSegment)
        }
        await defer_reconciliation(
            self.ctx, self.agent_id, [item for item in record if item.key not in sealed]
        )
        return partition_halted_inputs(
            [item for item in attempt.committed if item.key in sealed],
            attempt.taken_back,
            [item for item in record if item.key in sealed],
            absent,
            confirmed,
        )

    async def halt(self, attempt: HaltedAttempt) -> HaltedSettlement:
        decision = await self._halt_inputs(attempt)
        for entry in decision.commit_answered:
            await commit_reconciled(self.ctx, self.agent_id, [entry], direct=self.direct)
            self.on_commit(human_input=entry.human)
        requeued = await settle_halted_turn(
            self.ctx,
            self.agent_id,
            decision.to_requeue,
            reason=attempt.reason,
            record_breaker=attempt.record_breaker,
        )
        return HaltedSettlement(requeued=requeued, answered_in_record=decision.answered_keys)

    async def _sendable_rows(self, rows: list[ClaimedInbound]) -> list[ClaimedInbound]:
        if not self.direct:
            return rows
        ready: list[ClaimedInbound] = []
        unsent: list[Handed] = []
        for row in rows:
            if (row.payload or {}).get(RESERVATION_FIELD) is True:
                unsent.append(_handed_of(row))
            else:
                ready.append(row)
        await requeue_handed(self.ctx, self.agent_id, unsent)
        return ready

    async def adopt_claimed(self) -> RecoveryAdoption:
        claimed = await claimed_deliverable(
            self.ctx, self.agent_id, direct=self.direct, include_deferred=True
        )
        rows = await self._sendable_rows(claimed)
        if not rows:
            return RecoveryAdoption()
        handed = group_handed_rows(
            [
                (recorded_input_key(row.id, row.payload), _handed_of(row), is_passive(row))
                for row in rows
            ]
        )
        plan = await reconcile_handed(self.bridge, self.agent_id, handed, where="session_start")
        if plan is None:
            if self.direct:
                await defer_reconciliation(self.ctx, self.agent_id, handed)
            else:
                _ = await mark_unconfirmed(self.ctx, self.agent_id, handed, self.on_commit)
            return RecoveryAdoption()
        _ = await self._apply(plan)
        deferred = {row.id for row in rows if is_deferred(row)}
        keep = tuple(item for item in plan.keep if not deferred.intersection(item.row_ids))
        return await self._continuation(rows, keep, tuple(plan.commit))

    async def _continuation(
        self,
        rows: Sequence[ClaimedInbound],
        keep: tuple[Handed, ...],
        committed: tuple[Handed, ...],
    ) -> RecoveryAdoption:
        if not self.direct or not keep:
            settled = (*committed, *keep)
            if not settled:
                return RecoveryAdoption()
            newest = max((row for item in settled for row in item.row_ids), default=0)
            resume = (Handed(f"reconciled-resume-{newest}", None), RESUME_AFTER_RESTART)
            return RecoveryAdoption(keep, resume)
        marked = {row.id for row in rows if (row.payload or {}).get(CONTINUATION_FIELD)}
        fresh = tuple(item for item in keep if not marked.intersection(item.row_ids))
        old = tuple(item for item in keep if marked.intersection(item.row_ids))
        await defer_reconciliation(self.ctx, self.agent_id, old)
        if not fresh:
            return RecoveryAdoption()
        key = await reserve_continuation(self.ctx, self.agent_id, fresh)
        return RecoveryAdoption(
            fresh, (Handed(key, None), RESUME_AFTER_RESTART), stdin_continuation=True
        )

    async def recheck(self, kept: Sequence[Handed]) -> None:
        plan = await reconcile_handed(self.bridge, self.agent_id, kept, where="after_resume")
        if plan is None:
            if self.direct:
                await defer_reconciliation(self.ctx, self.agent_id, kept)
            else:
                _ = await mark_unconfirmed(self.ctx, self.agent_id, kept, self.on_commit)
            return
        _ = await self._apply(plan)
        await defer_reconciliation(self.ctx, self.agent_id, plan.keep)


def _handed_of(row: ClaimedInbound) -> Handed:
    return Handed(row_input_key(row.id, row.payload), row.id, human=is_human_wake_item(row))
