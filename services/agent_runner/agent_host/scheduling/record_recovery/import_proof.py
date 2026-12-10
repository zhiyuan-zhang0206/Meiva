# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from dataclasses import replace
from pathlib import Path

from base.lm.harness.session.transcript.record_file import RecordReadBudgetError
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    FileBatch,
    ReadBudget,
    ReanchorRequest,
    RowWitness,
    SourceCandidate,
    SourceCut,
    SourceUnprovenError,
    pin_cuts,
    reanchor_record,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    TIMING,
    RecoveryBinding,
    SourceRegistration,
    SourceWatermark,
    TimelinePending,
)
from services.agent_runner.agent_host.scheduling.record_recovery.sidecars import pin_timing_cut


def registry_cuts_match(sources: tuple[SourceRegistration, ...], budget: ReadBudget) -> bool:
    main = next((source.path for source in sources if source.kind == RECORD), None)
    if main is None:
        return False
    try:
        return all(_source_matches(source, main, budget) for source in sources)
    except (OSError, SourceUnprovenError, RecordReadBudgetError):
        return False


def _asserted_cuts(source: SourceRegistration) -> tuple[SourceCut, ...]:
    cuts = (source.start, source.settled, source.handoff)
    return cuts if source.prior_end is None else (*cuts, source.prior_end)


def _source_matches(source: SourceRegistration, main: Path, budget: ReadBudget) -> bool:
    cuts = _asserted_cuts(source)
    if source.kind == TIMING:
        observed = pin_timing_cut(main, budget=budget)
        return all(cut in (ZERO_CUT, observed) for cut in cuts)
    try:
        observed = pin_cuts(source.path, {cut.position for cut in cuts}, budget)
    except FileNotFoundError:
        return source.kind != RECORD and all(cut == ZERO_CUT for cut in cuts)
    return all(observed[cut.position] == cut for cut in cuts)


def reanchor_source(
    binding: RecoveryBinding,
    source: SourceWatermark,
    witnesses: list[RowWitness],
    budget: ReadBudget,
    reason: str,
) -> tuple[FileBatch, tuple[tuple[TimelinePending, SourceCandidate], ...]]:
    refs = tuple(
        TimelinePending.parse(ref) for ref in source.pending_refs if TimelinePending.is_ref(ref)
    )
    request = ReanchorRequest(
        source.cut,
        (source.epoch_start, source.start_anchor_digest),
        source.handoff_end,
        {ref.digest for ref in refs},
    )
    batch, relocated = reanchor_record(
        Path(source.locator), request, binding.harness, witnesses, budget, reason
    )
    pending = tuple(
        (replace(ref, start=row.main_offset, end=row.record_end), row)
        for ref in refs
        if (row := relocated.get(ref.digest)) is not None
        and row.main_offset is not None
        and row.record_end is not None
    )
    return batch, pending
