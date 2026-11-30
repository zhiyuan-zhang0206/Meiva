# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from pathlib import Path

from base.lm.harness.session.transcript.record_file import RecordReadBudgetError
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCut,
    SourceUnprovenError,
    pin_cuts,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    TIMING,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.sidecars import read_timings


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
        observed = read_timings(main, budget=budget).cut
        return all(cut in (ZERO_CUT, observed) for cut in cuts)
    try:
        observed = pin_cuts(source.path, {cut.position for cut in cuts}, budget)
    except FileNotFoundError:
        return source.kind != RECORD and all(cut == ZERO_CUT for cut in cuts)
    return all(observed[cut.position] == cut for cut in cuts)
