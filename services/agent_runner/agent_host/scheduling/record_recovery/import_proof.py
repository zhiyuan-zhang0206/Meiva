# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from collections import Counter
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field, replace
from hashlib import sha256
from io import BufferedReader
from itertools import chain, islice, pairwise, tee, zip_longest
from pathlib import Path
from typing import Self

from base.agents.history.runtime_locators import anchor_digest
from base.lm.harness.claude.transcript.parse import is_bookkeeping
from base.lm.harness.session.transcript.record_file import (
    Position,
    RecordReadBudgetError,
    extend_jsonl_anchor,
    rows_after,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    IDENTITY_PREFIX,
    ZERO_CUT,
    FileBatch,
    PrefixCheck,
    ReadBudget,
    RecordMove,
    RecordRepair,
    RowWitness,
    SourceCandidate,
    SourceCut,
    SourcePrefixError,
    SourceUnprovenError,
    file_snapshot,
    pin_cuts,
    read_sealed_rows,
    record_bytes_key,
    record_identity,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    TIMING,
    PendingRevision,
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


class AmbiguousRecordDigestError(SourceUnprovenError):
    pass


def repairable(binding: RecoveryBinding, source: SourceWatermark) -> bool:
    return (
        binding.state == "active"
        and source.source_kind == RECORD
        and source.range_end is None
        and source.complete_position >= source.handoff_end
    )


def reanchor_source(
    binding: RecoveryBinding,
    source: SourceWatermark,
    witnesses: list[RowWitness],
    budget: ReadBudget,
    reason: str,
) -> tuple[
    FileBatch, tuple[tuple[TimelinePending, SourceCandidate], ...], tuple[TimelinePending, ...]
]:
    refs = tuple(
        TimelinePending.parse(ref) for ref in source.pending_refs if TimelinePending.is_ref(ref)
    )
    request = ReanchorRequest(
        source.cut,
        (source.epoch_start, source.start_anchor_digest),
        source.handoff_end,
        {ref.digest for ref in refs},
        source.legacy_settled_cut,
        source.handoff_anchor_digest,
        {ref.identity: ref.digest for ref in refs if ref.identity is not None},
    )
    batch, relocated = reanchor_record(
        Path(source.locator), request, binding.harness, witnesses, budget, reason
    )
    moves = {move.old_start: move for move in batch.repair.moves} if batch.repair else {}
    pending: list[tuple[TimelinePending, SourceCandidate]] = []
    waiting: list[TimelinePending] = []
    for ref in refs:
        row = relocated.get(ref.digest)
        if row is None or row.main_offset is None or row.record_end is None:
            raise SourceUnprovenError("a pending timeline row cannot be relocated")
        identity = record_identity(binding.harness, row.data)
        if row.record_end > batch.cut.position:
            following = PendingRevision(row.main_offset, row.record_end, row.content_digest)
            current = _reposition_pending(ref, moves.get(ref.start))
            waiting.append(replace(current, identity=identity, following=following))
        else:
            revised = replace(
                ref,
                start=row.main_offset,
                end=row.record_end,
                digest=row.content_digest,
                identity=identity,
                following=None,
            )
            pending.append((revised, row))
    return batch, tuple(pending), tuple(waiting)


def _reposition_pending(ref: TimelinePending, move: RecordMove | None) -> TimelinePending:
    if move is None or move.digest != ref.digest or ref.end - ref.start != move.length:
        return ref
    return replace(ref, start=move.new_start, end=move.new_start + move.length)


def read_timeline_pending(
    source: SourceWatermark, batch: FileBatch, budget: ReadBudget
) -> tuple[tuple[tuple[TimelinePending, SourceCandidate], ...], tuple[TimelinePending, ...]]:
    if source.source_kind != RECORD:
        return (), ()
    cut = batch.cut
    pending: list[tuple[TimelinePending, SourceCandidate]] = []
    waiting: list[TimelinePending] = []
    for ref in source.pending_refs:
        if not TimelinePending.is_ref(ref):
            continue
        current = TimelinePending.parse(ref)
        if (following := current.following) is not None:
            if following.end > cut.position:
                if not batch.more:
                    raise SourcePrefixError("pending timeline revision is missing from the record")
                waiting.append(current)
                continue
            current = replace(
                current,
                start=following.start,
                end=following.end,
                digest=following.digest,
                following=None,
            )
        limit = cut.position if following is not None else source.complete_position
        row = _read_pending_row(source, current, limit, budget)
        pending.append((current, row))
    return tuple(pending), tuple(waiting)


def _read_pending_row(
    source: SourceWatermark, pending: TimelinePending, limit: int, budget: ReadBudget
) -> SourceCandidate:
    if not source.epoch_start <= pending.start < pending.end <= limit:
        raise SourcePrefixError("pending timeline row lies outside the sealed range")
    try:
        rows, more = read_sealed_rows(Path(source.locator), pending.start, pending.end, budget)
    except SourceUnprovenError as exc:
        raise SourcePrefixError(str(exc)) from exc
    if more or len(rows) != 1 or rows[0].content_digest != pending.digest:
        raise SourcePrefixError("pending timeline row differs from the sealed source")
    return rows[0]


@dataclass(frozen=True, slots=True)
class ReanchorRequest:
    cursor: SourceCut
    floor: tuple[int, str]
    handoff_end: int
    pending_digests: Collection[str]
    inherited_end: int = 0
    handoff_digest: str | None = None
    pending_identities: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _LocatedLine:
    cut: SourceCut
    start: int
    size: int
    candidate: SourceCandidate | None
    malformed: bool
    bookkeeping: bool = False


@dataclass(frozen=True, slots=True)
class _LegacyPositions:
    witnesses: dict[int, RowWitness]
    following: dict[int, int]

    @classmethod
    def from_witnesses(cls, witnesses: Collection[RowWitness]) -> Self:
        offsets = sorted({row.source_offset for row in witnesses})
        return cls(
            {row.source_offset: row for row in witnesses if row.fact_key == str(row.source_offset)},
            dict(pairwise(offsets)),
        )


@dataclass(slots=True)
class _SettledRows:
    by_digest: dict[str, RowWitness]
    locations: set[tuple[str, int]]
    ambiguous_digests: set[str]
    by_id: dict[str, RowWitness]
    pending_ids: dict[str, str]
    inherited: SourceCut
    legacy: _LegacyPositions
    old_cut: SourceCut
    pending_digests: Collection[str]
    floor_shift: int
    found_witness: bool = False
    prefix_proved: bool = True
    observed_digests: set[str] = field(default_factory=set)
    recovered: dict[str, RowWitness] = field(default_factory=dict)

    @classmethod
    def from_witnesses(
        cls,
        request: ReanchorRequest,
        witnesses: Collection[RowWitness],
        inherited: SourceCut,
        floor_shift: int,
    ) -> "_SettledRows":
        locations = {(row.content_digest, row.source_offset) for row in witnesses}
        counts = Counter(digest for digest, _ in locations)
        by_id = {row.fact_key: row for row in witnesses if row.fact_key.startswith(IDENTITY_PREFIX)}
        return cls(
            {row.content_digest: row for row in witnesses if counts[row.content_digest] == 1},
            locations,
            {digest for digest, count in counts.items() if count > 1},
            by_id,
            {
                **{
                    key: row.content_digest
                    for key, row in by_id.items()
                    if row.content_digest in request.pending_digests
                },
                **request.pending_identities,
            },
            inherited,
            _LegacyPositions.from_witnesses(witnesses),
            request.cursor,
            request.pending_digests,
            floor_shift,
        )

    def learn(self, line: _LocatedLine, identity: str | None) -> None:
        row = line.candidate
        if line.cut.position <= self.inherited.position:
            return
        if row is None:
            self.prefix_proved = self.prefix_proved and not line.malformed
            return
        digest = row.content_digest
        self.prefix_proved = (
            self.prefix_proved
            and line.cut.position - self.floor_shift <= self.old_cut.position
            and (digest, line.start - self.floor_shift) in self.locations
        )
        if line.bookkeeping:
            return
        witness = self.by_digest.get(digest)
        if identity is None:
            self._learn_digest(digest, witness)
        elif witness is not None and identity not in self.by_id:
            _ = self.recovered.setdefault(identity, witness)
        if (
            witness is not None
            or digest in self.ambiguous_digests
            or (identity is not None and identity in self.by_id)
        ):
            self.found_witness = True

    def learn_antigravity_revision(
        self, line: _LocatedLine, following: _LocatedLine, after: _LocatedLine, identity: str
    ) -> None:
        row = line.candidate
        old_start = line.start - self.floor_shift
        if (
            row is None
            or not self.prefix_proved
            or (row.content_digest, old_start) in self.locations
        ):
            return
        if (
            identity in self.by_id
            or row.content_digest in self.by_digest
            or (witness := self.legacy.witnesses.get(old_start)) is None
        ):
            return
        next_offset = self.legacy.following.get(old_start)
        next_witness = _following_step(row, following, next_offset, self.locations)
        if next_witness is None or next_offset is None:
            return
        if (
            _following_step(
                next_witness, after, self.legacy.following.get(next_offset), self.locations
            )
            is not None
        ):
            self.recovered[identity] = witness
            if witness.content_digest in self.pending_digests:
                self.pending_ids[identity] = witness.content_digest

    def _learn_digest(self, digest: str, witness: RowWitness | None) -> None:
        known = witness is not None or digest in self.ambiguous_digests
        if known and digest in self.observed_digests and not self.prefix_proved:
            raise AmbiguousRecordDigestError(
                "ambiguous committed row digest without provider identity"
            )
        if known:
            self.observed_digests.add(digest)

    def was_settled(self, row: SourceCandidate, identity: str | None) -> bool:
        return (
            row.content_digest in self.by_digest
            or row.content_digest in self.ambiguous_digests
            or (identity is not None and (identity in self.by_id or identity in self.recovered))
        )

    def was_rewritten(self, row: SourceCandidate, identity: str | None) -> bool:
        if identity is None:
            return False
        original = self.by_id.get(identity) or self.recovered.get(identity)
        return (
            original is not None
            and original.content_digest != row.content_digest
            and self.pending_digest(row, identity) is None
        )

    def pending_digest(self, row: SourceCandidate, identity: str | None) -> str | None:
        observed = row.content_digest
        if identity is not None and (current := self.pending_ids.get(identity)) is not None:
            if observed == current or not (
                observed in self.by_digest or observed in self.ambiguous_digests
            ):
                return current
            return None
        return observed if observed in self.pending_digests else None


def _following_step(
    preceding: SourceCandidate,
    line: _LocatedLine,
    offset: int | None,
    locations: set[tuple[str, int]],
) -> SourceCandidate | None:
    row = line.candidate
    if row is None or offset is None or (row.content_digest, offset) not in locations:
        return None
    step, following_step = preceding.data.get("step_index"), row.data.get("step_index")
    if type(step) is int and type(following_step) is int and following_step == step + 1:
        return row
    return None


@dataclass(slots=True)
class _SequentialBatch:
    cut: SourceCut
    anchor: SourceCut
    fresh: list[SourceCandidate] = field(default_factory=list)
    pending: dict[str, SourceCandidate] = field(default_factory=dict)
    aliases: list[tuple[str, str, int]] = field(default_factory=list)
    moves: dict[int, RecordMove] = field(default_factory=dict)
    bytes_read: int = 0
    skipped: int = 0
    limited: bool = False
    diverged: bool = False

    def observe(
        self, line: _LocatedLine, identity: str | None, settled: _SettledRows, budget: ReadBudget
    ) -> None:
        row = line.candidate
        if row is None:
            self._advance(line, proved=not line.malformed)
            if line.malformed and not self.limited:
                self.skipped += line.size
            return
        if (digest := settled.pending_digest(row, identity)) is not None:
            previous = self.pending.get(digest)
            if (
                previous is None
                or row.content_digest != digest
                or previous.content_digest == digest
            ):
                self.pending[digest] = row
        if line.cut.position <= settled.inherited.position:
            self._advance(line, proved=True)
        elif line.bookkeeping or settled.was_settled(row, identity):
            self._settled_line(line, row, identity, settled)
        else:
            self._fresh_line(line, row, budget)

    def _advance(self, line: _LocatedLine, *, proved: bool) -> None:
        if not self.limited:
            self.cut = line.cut
        self.diverged = self.diverged or not proved
        if not self.diverged:
            self.anchor = line.cut

    def _settled_line(
        self, line: _LocatedLine, row: SourceCandidate, identity: str | None, settled: _SettledRows
    ) -> None:
        unchanged = (row.content_digest, line.start) in settled.locations
        self._advance(line, proved=unchanged and line.cut.position <= settled.old_cut.position)
        previous = settled.by_digest.get(row.content_digest)
        if previous is None and identity is not None:
            previous = settled.by_id.get(identity)
        if (
            self.diverged
            and previous is not None
            and previous.source_offset >= self.anchor.position - settled.floor_shift
            and previous.content_digest == row.content_digest
        ):
            _ = self.moves.setdefault(
                previous.source_offset,
                RecordMove(
                    previous.source_offset,
                    line.start,
                    line.size,
                    row.content_digest,
                    anchor_digest(row.data),
                    row.data.get("type") == "USER_INPUT",
                ),
            )
        needs_alias = identity is None if self.limited else not unchanged
        if needs_alias:
            self.aliases.append((record_bytes_key(row), row.content_digest, line.start))
        if not self.limited and settled.was_rewritten(row, identity):
            self.skipped += line.size

    def _fresh_line(self, line: _LocatedLine, row: SourceCandidate, budget: ReadBudget) -> None:
        if (
            self.limited
            or len(self.fresh) >= budget.max_rows
            or (self.fresh and self.bytes_read + line.size > budget.max_bytes)
        ):
            self.limited = True
            return
        self._advance(line, proved=False)
        self.fresh.append(row)
        self.bytes_read += line.size


def reanchor_record(
    path: Path,
    request: ReanchorRequest,
    harness: str,
    witnesses: Collection[RowWitness],
    budget: ReadBudget,
    reason: str,
) -> tuple[FileBatch, dict[str, SourceCandidate]]:
    with file_snapshot(path) as (handle, stamp):
        inherited = _inherited_prefix(path, request, budget)
        floor, relocated = _prove_epoch_floor(handle, request, harness, witnesses, budget)
        settled = _SettledRows.from_witnesses(
            request, witnesses, inherited, floor.position - request.floor[0]
        )
        lines = _owned_lines(handle, floor, budget, harness)
        for line, following, after in _with_following_lines(lines):
            identity = record_identity(harness, line.candidate.data) if line.candidate else None
            if harness == "antigravity" and following and after and identity:
                settled.learn_antigravity_revision(line, following, after, identity)
            settled.learn(line, identity)
        if not settled.found_witness:
            raise SourceUnprovenError("no committed source row proves the rewritten source")
        selected = _SequentialBatch(floor, floor, diverged=relocated)
        for line in _owned_lines(handle, floor, budget, harness):
            identity = record_identity(harness, line.candidate.data) if line.candidate else None
            selected.observe(line, identity, settled, budget)
    return _finish_reanchor(request, selected, settled, stamp, reason, floor if relocated else None)


def _with_following_lines(
    lines: Iterator[_LocatedLine],
) -> Iterator[tuple[_LocatedLine, _LocatedLine | None, _LocatedLine | None]]:
    current, next_line, after = tee(lines, 3)
    for line, following, later in zip_longest(
        current, islice(next_line, 1, None), islice(after, 2, None)
    ):
        if line is not None:
            yield line, following, later


def _inherited_prefix(path: Path, request: ReanchorRequest, budget: ReadBudget) -> SourceCut:
    if request.inherited_end <= request.floor[0]:
        return ZERO_CUT
    cut = pin_cuts(path, (request.handoff_end,), budget)[request.handoff_end]
    if cut.anchor_digest != request.handoff_digest:
        raise SourceUnprovenError("the inherited record prefix no longer matches the handoff cut")
    return cut


def _finish_reanchor(
    request: ReanchorRequest,
    selected: _SequentialBatch,
    settled: _SettledRows,
    stamp: tuple[int, int, int, int, int],
    reason: str,
    relocated_floor: SourceCut | None,
) -> tuple[FileBatch, dict[str, SourceCandidate]]:
    cut = selected.cut
    if cut.position < request.handoff_end:
        raise SourceUnprovenError("re-anchoring would cross the historical handoff boundary")
    facts = tuple(
        (identity, witness.content_digest, witness.source_offset)
        for identity, witness in settled.recovered.items()
    )
    repair = RecordRepair(
        selected.anchor,
        selected.skipped,
        reason,
        (*facts, *selected.aliases),
        tuple(selected.moves.values()),
        relocated_floor,
    )
    batch = FileBatch(
        cut,
        tuple(selected.fresh),
        selected.limited,
        stamp,
        PrefixCheck(stamp, cut, cut, None),
        repair=repair,
    )
    return batch, selected.pending


def _prove_epoch_floor(
    handle: BufferedReader,
    request: ReanchorRequest,
    harness: str,
    witnesses: Collection[RowWitness],
    budget: ReadBudget,
) -> tuple[SourceCut, bool]:
    offset, digest = request.floor
    if offset == 0:
        return ZERO_CUT, False
    lines = _raw_lines(handle, ZERO_CUT, budget)
    for _start, cut, _raw in lines:
        if cut.position >= offset:
            break
    else:
        raise SourceUnprovenError("the epoch floor is beyond the last complete row")
    if cut.position == offset and cut.anchor_digest == digest:
        return cut, False
    if (
        harness == "antigravity"
        and offset == request.inherited_end == request.handoff_end
        and _rewritten_floor_matches(handle, lines, request, cut.ordinal, witnesses, budget)
    ):
        return cut, True
    raise SourceUnprovenError("the rewritten record does not prove its epoch floor")


def _rewritten_floor_matches(
    handle: BufferedReader,
    lines: Iterator[tuple[int, SourceCut, bytes]],
    request: ReanchorRequest,
    floor_ordinal: int,
    witnesses: Collection[RowWitness],
    budget: ReadBudget,
) -> bool:
    known = {(w.source_offset, w.content_digest) for w in witnesses}
    first, second = next(lines, None), next(lines, None)
    if first is None or second is None:
        return False
    pair = (first[2], second[2])
    floor = request.floor[0]
    second_start = floor + len(pair[0])
    after_pair = second_start + len(pair[1])
    if after_pair > request.cursor.position:
        return False
    if (floor, sha256(pair[0]).hexdigest()) not in known or (
        second_start,
        sha256(pair[1]).hexdigest(),
    ) not in known:
        return False
    matched = _matches_sealed_range(
        chain(pair, (raw for _, _, raw in lines)),
        SourceCut(floor, floor_ordinal, request.floor[1]),
        request.cursor,
    )
    _require_unique_floor_pair(handle, budget, pair)
    return matched


def _matches_sealed_range(rows: Iterator[bytes], floor: SourceCut, saved: SourceCut) -> bool:
    cut = floor
    for raw in rows:
        cut = _extend_line(cut, raw)
        if cut.position >= saved.position:
            return cut == saved
    return False


def _require_unique_floor_pair(
    handle: BufferedReader, budget: ReadBudget, pair: tuple[bytes, bytes]
) -> None:
    _ = handle.seek(0)
    matches = (rows for rows in pairwise(_complete_lines(handle, budget)) if rows == pair)
    if next(matches, None) is None:
        raise SourceUnprovenError("the proved Antigravity epoch floor changed during recovery")
    if next(matches, None) is not None:
        raise AmbiguousRecordDigestError("replayed Antigravity epoch floor witnesses")


def _owned_lines(
    handle: BufferedReader, floor: SourceCut, budget: ReadBudget, harness: str
) -> Iterator[_LocatedLine]:
    for start, cut, raw in _raw_lines(handle, floor, budget):
        yield _decode_line(start, cut, raw, harness)


def _raw_lines(
    handle: BufferedReader, cursor: SourceCut, budget: ReadBudget
) -> Iterator[tuple[int, SourceCut, bytes]]:
    _ = handle.seek(cursor.position)
    for raw in _complete_lines(handle, budget):
        start = cursor.position
        cursor = _extend_line(cursor, raw)
        yield start, cursor, raw


def _extend_line(cut: SourceCut, raw: bytes) -> SourceCut:
    return SourceCut(
        cut.position + len(raw), cut.ordinal + 1, extend_jsonl_anchor(cut.anchor_digest, raw)
    )


def _complete_lines(handle: BufferedReader, budget: ReadBudget) -> Iterator[bytes]:
    while raw := handle.readline(budget.single_row_bytes + 1):
        if len(raw) > budget.single_row_bytes:
            raise SourceUnprovenError("a re-anchor search row exceeds the read budget")
        if not raw.endswith(b"\n"):
            break
        yield raw


def _decode_line(start: int, cursor: SourceCut, raw: bytes, harness: str) -> _LocatedLine:
    decoded = rows_after(Position(0, start, 0, ""), raw)
    if not decoded:
        return _LocatedLine(cursor, start, len(raw), None, malformed=False)
    if (row := decoded[0].row) is None:
        return _LocatedLine(cursor, start, len(raw), None, malformed=True)
    candidate = SourceCandidate(
        str(start), start, sha256(raw).hexdigest(), row, record_end=cursor.position
    )
    return _LocatedLine(
        cursor,
        start,
        len(raw),
        candidate,
        malformed=False,
        bookkeeping=harness == "claude_code" and is_bookkeeping(row.get("type")),
    )
