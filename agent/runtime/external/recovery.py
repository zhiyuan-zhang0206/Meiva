from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from agent.db import ClaimedInbound
from agent.preparation.inbound import is_human_wake_item
from base.agents.context import MeivaContext
from base.agents.messages.harness_input_key import recorded_input_key
from base.agents.messages.inbound import (
    EXTERNAL_DEFERRED,
    EXTERNAL_RESERVATION_FIELD,
    EXTERNAL_STDIN_CONTINUATION,
)
from base.lm.harness.engine import TurnEngine
from base.lm.harness.session.evidence.model import (
    ConfirmedOutput,
    OutputEvidence,
)
from base.log import logger

from .continuations import (
    ContinuationWork,
    due_continuation,
    reserve_continuation,
    seal_continuation,
)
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
    CommitNotification,
    apply_reconciled,
    defer_reconciliation,
    delivery_recovery_rows,
    is_passive,
    mark_unconfirmed,
    reconcile_handed,
    requeue_handed,
    settle_halted_turn,
)
from .submission import commit_handed, repair_legacy_pickups


@dataclass(frozen=True, slots=True)
class RecoveryAdoption:
    keep: tuple[Handed, ...] = ()
    resume: tuple[Handed, str] | None = None
    continuation: ContinuationWork | None = None

    @property
    def stdin_continuation(self) -> bool:
        return self.continuation is not None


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
    keep_session: bool = False


@dataclass(frozen=True, slots=True)
class DeliveryRecovery:
    ctx: MeivaContext
    agent_id: int
    bridge: TurnEngine
    on_commit: CommitNotification
    direct: bool
    evidence: RecoveryEvidence
    continuation_timeout_seconds: float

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
        return await reconcile_handed(
            self.bridge, self.agent_id, unsettled, where="after_failure", direct=self.direct
        )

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
            _ = await defer_reconciliation(self.ctx, self.agent_id, unsettled, self.on_commit)
            return []
        return await mark_unconfirmed(self.ctx, self.agent_id, unsettled, self.on_commit)

    async def _halt_inputs(self, attempt: HaltedAttempt) -> HaltedInputs:
        plan = None
        if attempt.unsettled:
            try:
                if attempt.keep_session:
                    plan = await reconcile_handed(
                        self.bridge, self.agent_id, attempt.unsettled, where="halted", direct=True
                    )
                else:
                    plan = await self._reconcile_retired(attempt.unsettled)
            except Exception:
                logger.opt(exception=True).warning(
                    "could not read the harness record for a halted turn",
                    event="harness_reconcile_failed",
                    agent_id=self.agent_id,
                    where="after_halted_turn",
                    keys=[item.key for item in attempt.unsettled],
                )
        if self.direct:
            return await self._strict_halt(attempt, plan)
        record, absent = split_reconciled_for_halt(attempt.unsettled, plan)
        keys = list(dict.fromkeys(item.key for item in (*attempt.committed, *record)))
        legacy = self.evidence.legacy_output
        confirmed = await legacy(keys) if keys and legacy is not None else frozenset[str]()
        return partition_halted_inputs(
            attempt.committed, attempt.taken_back, record, absent, confirmed
        )

    async def _confirmed_output_keys(self, attempt: HaltedAttempt) -> tuple[str, ...]:
        keys = list(dict.fromkeys(item.key for item in (*attempt.committed, *attempt.unsettled)))
        output = self.evidence.output
        if not keys or output is None:
            return ()
        evidence = await output(keys)
        return tuple(key for key in keys if isinstance(evidence.get(key), ConfirmedOutput))

    async def _strict_halt(self, attempt: HaltedAttempt, plan: Reconciled | None) -> HaltedInputs:
        answered = await self._confirmed_output_keys(attempt)
        in_context = {item.key for item in plan.commit} if plan is not None else set[str]()
        confirmed = in_context | set(answered) | {item.key for item in attempt.committed}
        commit = tuple(item for item in attempt.unsettled if item.key in confirmed)
        _ = await defer_reconciliation(
            self.ctx,
            self.agent_id,
            [item for item in attempt.unsettled if item.key not in confirmed],
            self.on_commit,
        )
        requeue = tuple(item for item in attempt.taken_back if item.key not in confirmed)
        return HaltedInputs(requeue, commit, answered)

    async def halt(self, attempt: HaltedAttempt) -> HaltedSettlement:
        decision = await self._halt_inputs(attempt)
        for entry in decision.commit_answered:
            if await commit_handed(self.ctx, self.agent_id, [entry], direct=self.direct):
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
            if (row.payload or {}).get(EXTERNAL_RESERVATION_FIELD) is True:
                unsent.append(_handed_of(row))
            else:
                ready.append(row)
        await requeue_handed(self.ctx, self.agent_id, unsent)
        return ready

    async def adopt_claimed(self) -> RecoveryAdoption:
        if (adopted := await self._adopt_due_continuation()) is not None:
            return adopted
        claimed, accepted = await delivery_recovery_rows(
            self.ctx,
            self.agent_id,
            direct=self.direct,
            include_deferred=True,
            repair_pickups=self.direct and self.ctx.seal_external_input_pickup is not None,
        )
        rows = await self._sendable_rows(claimed)
        if self.direct:
            await repair_legacy_pickups(self.ctx, self.agent_id, [*accepted, *rows])
        if not rows:
            return RecoveryAdoption()
        handed = group_handed_rows(
            [
                (recorded_input_key(row.id, row.payload), _handed_of(row), is_passive(row))
                for row in rows
            ]
        )
        plan = await reconcile_handed(
            self.bridge, self.agent_id, handed, where="session_start", direct=self.direct
        )
        if plan is None:
            if self.direct:
                _ = await defer_reconciliation(self.ctx, self.agent_id, handed, self.on_commit)
            else:
                _ = await mark_unconfirmed(self.ctx, self.agent_id, handed, self.on_commit)
            return RecoveryAdoption()
        _ = await self._apply(plan)
        if self.direct:
            return await self._adopt_provider_queue(rows, plan.keep)
        return _adopt_legacy(rows, plan)

    async def _adopt_due_continuation(self) -> RecoveryAdoption | None:
        if self.direct and (due := await due_continuation(self.ctx, self.agent_id)) is not None:
            work, expired = due
            return await self._recover_continuation(work, expired=expired)
        return None

    async def _adopt_provider_queue(
        self, rows: Sequence[ClaimedInbound], queued: tuple[Handed, ...]
    ) -> RecoveryAdoption:
        marked = {row.id for row in rows if (row.payload or {}).get(EXTERNAL_STDIN_CONTINUATION)}
        fresh = tuple(item for item in queued if not marked.intersection(item.row_ids))
        _ = await defer_reconciliation(
            self.ctx,
            self.agent_id,
            [item for item in queued if item not in fresh],
            self.on_commit,
        )
        if not fresh:
            return RecoveryAdoption()
        work = await reserve_continuation(
            self.ctx,
            self.agent_id,
            fresh,
            timeout_seconds=self.continuation_timeout_seconds,
            on_commit=self.on_commit,
        )
        return _advance_queue(work, fresh)

    async def _recover_continuation(
        self, work: ContinuationWork, *, expired: bool
    ) -> RecoveryAdoption | None:
        plan = await reconcile_handed(
            self.bridge, self.agent_id, work.cohort, where="resume_continuation", direct=True
        )
        if work.state == "planned" and not expired and plan is not None and plan.keep:
            return _advance_queue(work, plan.keep)
        await self._seal(work, plan)
        return None

    async def finish_continuation(self, work: ContinuationWork) -> None:
        plan = await reconcile_handed(
            self.bridge, self.agent_id, work.cohort, where="after_continuation", direct=True
        )
        await self._seal(work, plan)

    async def _seal(self, work: ContinuationWork, plan: Reconciled | None) -> None:
        confirmed = plan.commit if plan is not None else ()
        verdicts = dict.fromkeys((item.key for item in work.cohort), "unknown")
        if plan is not None:
            verdicts.update(
                dict.fromkeys((item.key for item in plan.keep), "persisted_undelivered")
            )
            verdicts.update(dict.fromkeys((item.key for item in confirmed), "in_context"))
        answers = await reconcile_handed(
            self.bridge,
            self.agent_id,
            (Handed(work.key, None),),
            where="continuation_receipt",
            direct=True,
        )
        verdicts[work.key] = "in_context" if answers is not None and answers.commit else "unknown"
        await seal_continuation(self.ctx, self.agent_id, work, confirmed, verdicts, self.on_commit)

    async def recheck(self, kept: Sequence[Handed]) -> None:
        plan = await reconcile_handed(
            self.bridge, self.agent_id, kept, where="after_resume", direct=self.direct
        )
        if plan is None:
            if self.direct:
                _ = await defer_reconciliation(self.ctx, self.agent_id, kept, self.on_commit)
            else:
                _ = await mark_unconfirmed(self.ctx, self.agent_id, kept, self.on_commit)
            return
        _ = await self._apply(plan)
        _ = await defer_reconciliation(self.ctx, self.agent_id, plan.keep, self.on_commit)


def _adopt_legacy(rows: Sequence[ClaimedInbound], plan: Reconciled) -> RecoveryAdoption:
    deferred = {row.id for row in rows if (row.payload or {}).get(EXTERNAL_DEFERRED) is True}
    keep = tuple(item for item in plan.keep if not deferred.intersection(item.row_ids))
    settled = (*plan.commit, *keep)
    if not settled:
        return RecoveryAdoption()
    newest = max((row for item in settled for row in item.row_ids), default=0)
    return RecoveryAdoption(
        keep, (Handed(f"reconciled-resume-{newest}", None), RESUME_AFTER_RESTART)
    )


def _advance_queue(work: ContinuationWork, keep: tuple[Handed, ...]) -> RecoveryAdoption:
    return RecoveryAdoption(keep, (Handed(work.key, None), RESUME_AFTER_RESTART), work)


def _handed_of(row: ClaimedInbound) -> Handed:
    return Handed.from_claim(row, human=is_human_wake_item(row))
