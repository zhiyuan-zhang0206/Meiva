# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Generator, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from io import BufferedReader
from os import fstat, stat_result
from pathlib import Path
from stat import S_ISREG

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.session.transcript.record_file import (
    Position,
    RecordReadBudgetError,
    extend_jsonl_anchor,
    rows_after,
)

type SourceStamp = tuple[int, int, int, int, int]


class SourceUnprovenError(ValueError):
    pass


class SourcePrefixError(SourceUnprovenError):
    pass


@dataclass(frozen=True, slots=True)
class SourceCut:
    position: int
    ordinal: int
    anchor_digest: str


ZERO_CUT = SourceCut(0, 0, sha256(b"").hexdigest())
type SourceExtent = tuple[int, str]


@dataclass(frozen=True, slots=True)
class PrefixCheck:
    stamp: SourceStamp
    cursor: SourceCut
    checked: SourceCut
    extent: SourceExtent | None

    @property
    def complete(self) -> bool:
        target = self.extent[0] if self.extent is not None else self.cursor.position
        return self.checked.position == target


_CHECKPOINT_PREFIX = "jsonl-prefix-v1"
_TIMING_CHECKPOINT_PREFIX = "timing-chunk-v1"
_PREFIX_STREAM_BYTES = 512 * 1024


@dataclass(frozen=True, slots=True)
class TimingCheck:
    stamp: SourceStamp
    anchor_digest: str
    processed: int
    total: int

    @property
    def complete(self) -> bool:
        return self.processed >= self.total


def _cut_fields(cut: SourceCut) -> tuple[object, ...]:
    return (cut.position, cut.ordinal, cut.anchor_digest)


def prefix_observation(check: PrefixCheck, signature: str | None) -> str:
    extent = check.extent or (-1, "-")
    fields = (*check.stamp, *_cut_fields(check.cursor), *_cut_fields(check.checked), *extent)
    return f"{_CHECKPOINT_PREFIX} {' '.join(map(str, fields))}\n{signature or ''}"


def timing_observation(check: TimingCheck, signature: str | None) -> str:
    fields = (*check.stamp, check.anchor_digest, check.processed, check.total)
    return f"{_TIMING_CHECKPOINT_PREFIX} {' '.join(map(str, fields))}\n{signature or ''}"


def observed_signature(observation: str | None) -> str | None:
    if observation and observation.startswith(
        (f"{_CHECKPOINT_PREFIX} ", f"{_TIMING_CHECKPOINT_PREFIX} ")
    ):
        return observation.partition("\n")[2] or None
    return observation


def timing_checkpoint(observation: str | None) -> TimingCheck | None:
    if observation is None or not observation.startswith(f"{_TIMING_CHECKPOINT_PREFIX} "):
        return None
    _, dev, inode, size, mtime, ctime, anchor, processed, total = observation.partition("\n")[
        0
    ].split(" ")
    return TimingCheck(
        (int(dev), int(inode), int(size), int(mtime), int(ctime)),
        anchor,
        int(processed),
        int(total),
    )


def prefix_checkpoint(observation: str | None) -> PrefixCheck | None:
    if observation is None or not observation.startswith(f"{_CHECKPOINT_PREFIX} "):
        return None
    (
        _,
        dev,
        inode,
        size,
        mtime,
        ctime,
        cp,
        co,
        cd,
        vp,
        vo,
        vd,
        ep,
        ed,
    ) = observation.partition("\n")[0].split(" ")
    extent = None if ep == "-1" else (int(ep), ed)
    return PrefixCheck(
        (int(dev), int(inode), int(size), int(mtime), int(ctime)),
        SourceCut(int(cp), int(co), cd),
        SourceCut(int(vp), int(vo), vd),
        extent,
    )


@dataclass(frozen=True, slots=True)
class ReadBudget:
    max_bytes: int
    max_rows: int
    max_prefix_bytes: int | None = None
    max_row_bytes: int | None = None
    max_sidecar_bytes: int | None = None

    def __post_init__(self) -> None:
        if min(self.max_bytes, self.max_rows) <= 0:
            raise ValueError("source read budgets must be positive")
        if self.max_prefix_bytes is not None and self.max_prefix_bytes <= 0:
            raise ValueError("source read budgets must be positive")
        if self.max_row_bytes is not None and self.max_row_bytes < self.max_bytes:
            raise ValueError("single-row read budget cannot be smaller than max_bytes")
        if self.max_sidecar_bytes is not None and self.max_sidecar_bytes <= 0:
            raise ValueError("sidecar read budget must be positive")

    @property
    def single_row_bytes(self) -> int:
        return self.max_bytes if self.max_row_bytes is None else self.max_row_bytes

    @property
    def sidecar_bytes(self) -> int:
        return self.max_bytes if self.max_sidecar_bytes is None else self.max_sidecar_bytes

    @property
    def prefix_stream_bytes(self) -> int:
        if self.max_prefix_bytes is None:
            return min(self.single_row_bytes, _PREFIX_STREAM_BYTES)
        return min(self.max_prefix_bytes, _PREFIX_STREAM_BYTES)


@dataclass(frozen=True, slots=True)
class SourceCandidate:
    key: str
    main_offset: int | None
    content_digest: str
    data: Mapping[str, object]
    source_offset: int | None = None
    record_end: int | None = None


@dataclass(frozen=True, slots=True)
class RecordRepair:
    anchor: SourceCut
    skipped_bytes: int
    reason: str
    recovered_facts: tuple[tuple[str, str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class FileBatch:
    cut: SourceCut
    candidates: tuple[SourceCandidate, ...]
    more: bool
    stamp: SourceStamp | None
    checkpoint: PrefixCheck | None = None
    timing_check: TimingCheck | None = None
    repair: RecordRepair | None = None


type CandidateDecoder = Callable[[int, Mapping[str, object], bytes], SourceCandidate]


def _file_stamp(stat: stat_result) -> SourceStamp:
    if not S_ISREG(stat.st_mode):
        raise SourceUnprovenError("the source is not a regular file")
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def probe(path: Path) -> SourceStamp | None:
    try:
        return _file_stamp(path.stat())
    except FileNotFoundError:
        return None


@contextmanager
def file_snapshot(path: Path) -> Generator[tuple[BufferedReader, SourceStamp]]:
    if probe(path) is None:
        raise FileNotFoundError(path)
    with path.open("rb") as handle:
        stamp = _file_stamp(fstat(handle.fileno()))
        yield handle, stamp
        if stamp != _file_stamp(fstat(handle.fileno())) or stamp != probe(path):
            raise SourceUnprovenError("the source changed while it was being read")


def _extend(cut: SourceCut, data: bytes) -> SourceCut:
    return SourceCut(
        cut.position + len(data),
        cut.ordinal + data.count(b"\n"),
        extend_jsonl_anchor(cut.anchor_digest, data),
    )


def _verify_pass(
    handle: BufferedReader, checked: SourceCut, target: int, budget: ReadBudget, limit: int
) -> SourceCut:
    _ = handle.seek(checked.position)
    remaining = target - checked.position
    data = handle.read(min(limit, remaining))
    complete = data[: data.rfind(b"\n") + 1]
    row_cap = budget.single_row_bytes
    if not complete and remaining > limit and limit < row_cap:
        # meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md
        line = data + handle.readline(min(remaining, row_cap) - len(data))
        complete = line if line.endswith(b"\n") else b""
    if not complete:
        if remaining <= max(limit, row_cap):
            raise SourceUnprovenError("the saved source cut is not a complete line boundary")
        raise RecordReadBudgetError("a single ordered source row exceeds the read budget")
    return _extend(checked, complete)


def _verify_to(
    handle: BufferedReader,
    checked: SourceCut,
    target: int,
    budget: ReadBudget,
    limit: int | None,
) -> SourceCut:
    if limit is not None:
        return _verify_pass(handle, checked, target, budget, limit)
    chunk = budget.prefix_stream_bytes
    while checked.position < target:
        checked = _verify_pass(handle, checked, target, budget, chunk)
    return checked


# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md
_ADMISSION_TAIL_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class VerifiedFileEnd:
    path: Path
    stamp: SourceStamp
    cut: SourceCut
    tail_digest: str
    cuts: tuple[tuple[int, SourceCut], ...]

    def matches(self) -> bool:
        if probe(self.path) != self.stamp:
            return False
        with file_snapshot(self.path) as (handle, stamp):
            return (
                stamp == self.stamp and _tail_digest(handle, self.cut.position) == self.tail_digest
            )


def _tail_digest(handle: BufferedReader, end: int) -> str:
    count = min(end, _ADMISSION_TAIL_BYTES)
    _ = handle.seek(end - count)
    return sha256(handle.read(count)).hexdigest()


def pin_file_end(
    path: Path,
    positions: Collection[int],
    budget: ReadBudget,
    *,
    previous: VerifiedFileEnd | None,
    checkpoint: PrefixCheck | None = None,
) -> tuple[VerifiedFileEnd, dict[int, SourceCut]]:
    with file_snapshot(path) as (handle, stamp):
        end = stamp[2]
        cuts = {0: ZERO_CUT}
        if checkpoint is not None and checkpoint.stamp == stamp:
            cuts[checkpoint.checked.position] = checkpoint.checked
        if previous is not None and _same_append_only_prefix(previous, path, stamp, handle):
            cuts.update(previous.cuts)
        for position in sorted({end, *positions}):
            if not 0 <= position <= end:
                raise SourceUnprovenError("the source does not cover the requested cut")
            if position not in cuts:
                start = cuts[max(key for key in cuts if key < position)]
                cuts[position] = _verify_to(handle, start, position, budget, None)
        proof = VerifiedFileEnd(
            path, stamp, cuts[end], _tail_digest(handle, end), tuple(cuts.items())
        )
    return proof, cuts


def _same_append_only_prefix(
    previous: VerifiedFileEnd, path: Path, stamp: SourceStamp, handle: BufferedReader
) -> bool:
    if previous.path != path or previous.stamp[:2] != stamp[:2]:
        return False
    if stamp != previous.stamp and stamp[2] <= previous.stamp[2]:
        return False
    return _tail_digest(handle, previous.cut.position) == previous.tail_digest


def pin_cuts(path: Path, positions: Collection[int], budget: ReadBudget) -> dict[int, SourceCut]:
    cuts: dict[int, SourceCut] = {}
    with file_snapshot(path) as (handle, stamp):
        checked = ZERO_CUT
        for position in sorted(set(positions)):
            if not 0 <= position <= stamp[2]:
                raise SourceUnprovenError("the source does not cover the requested cut")
            checked = _verify_to(handle, checked, position, budget, None)
            cuts[position] = checked
    return cuts


def pin_cut(path: Path, position: int, budget: ReadBudget) -> SourceCut:
    return pin_cuts(path, (position,), budget)[position]


def _complete_line_end_at_or_before(handle: BufferedReader, limit: int) -> int:
    pos = limit
    while pos > 0:
        low = max(0, pos - _PREFIX_STREAM_BYTES)
        _ = handle.seek(low)
        data = handle.read(pos - low)
        cut = data.rfind(b"\n")
        if cut >= 0:
            return low + cut + 1
        pos = low
    return 0


def complete_end_position(path: Path) -> int:
    with file_snapshot(path) as (handle, stamp):
        return _complete_line_end_at_or_before(handle, stamp[2])


def pin_complete_end(path: Path, budget: ReadBudget) -> SourceCut:
    with file_snapshot(path) as (handle, stamp):
        aligned = _complete_line_end_at_or_before(handle, stamp[2])
        return _verify_to(handle, ZERO_CUT, aligned, budget, None)


def _resume_check(
    stamp: SourceStamp, cut: SourceCut, extent: SourceExtent | None, prior: PrefixCheck | None
) -> SourceCut:
    if prior is None or prior.stamp != stamp or prior.cursor != cut:
        return ZERO_CUT
    if prior.extent != extent and prior.checked.position >= cut.position:
        return cut
    return prior.checked


def _check_prefix(
    handle: BufferedReader,
    stamp: SourceStamp,
    cut: SourceCut,
    extent: SourceExtent | None,
    prior: PrefixCheck | None,
    budget: ReadBudget,
) -> PrefixCheck:
    target = extent[0] if extent is not None else cut.position
    if not 0 <= cut.position <= target <= stamp[2]:
        raise SourceUnprovenError("the source does not cover the requested range")
    checked = _resume_check(stamp, cut, extent, prior)
    interrupted = (
        prior is not None and prior.cursor == cut and prior.stamp != stamp and not prior.complete
    )
    # meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md
    remaining = None if interrupted else budget.max_prefix_bytes
    checked = _extend_verified_prefix(handle, checked, cut, target, budget, remaining)
    if extent is not None and checked.position == target and checked.anchor_digest != extent[1]:
        raise SourceUnprovenError("the scanned source does not match its declared cut")
    return PrefixCheck(stamp, cut, checked, extent)


def _extend_verified_prefix(
    handle: BufferedReader,
    checked: SourceCut,
    cut: SourceCut,
    target: int,
    budget: ReadBudget,
    remaining: int | None,
) -> SourceCut:
    if checked.position < cut.position:
        start = checked.position
        checked = _verify_to(handle, checked, cut.position, budget, remaining)
        if remaining is not None:
            remaining -= checked.position - start
    if checked.position == cut.position and checked != cut:
        raise SourceUnprovenError("the ordered source prefix no longer matches the cut")
    if cut.position <= checked.position < target and (remaining is None or remaining > 0):
        checked = _verify_to(handle, checked, target, budget, remaining)
    return checked


def _record_candidate(offset: int, row: Mapping[str, object], raw: bytes) -> SourceCandidate:
    return SourceCandidate(
        str(offset), offset, sha256(raw).hexdigest(), row, record_end=offset + len(raw)
    )


def _candidates(
    start: int, data: bytes, decode: CandidateDecoder, *, skip_malformed: bool = False
) -> tuple[tuple[SourceCandidate, ...], int]:
    items: list[SourceCandidate] = []
    skipped = 0
    for row in rows_after(Position(start=0, offset=start, lines=0, sha256=""), data):
        if row.row is None:
            if skip_malformed:
                skipped += row.end - row.start
                continue
            raise SourceUnprovenError(f"malformed complete source row at {row.start}: {row.bad}")
        items.append(decode(row.start, row.row, data[row.start - start : row.end - start]))
    return tuple(items), skipped


def _read_tail(
    handle: BufferedReader, size: int, start: int, end: int | None, budget: ReadBudget
) -> tuple[bytes, bool]:
    stop = size if end is None else end
    if not start <= stop <= size:
        raise SourceUnprovenError("the source does not cover the requested range")
    remaining = stop - start
    tail = handle.read(min(remaining, budget.max_bytes))
    lines = tail.split(b"\n", budget.max_rows)
    complete = tail[: len(tail) - len(lines[-1])]
    more = start + len(tail) < stop or b"\n" in lines[-1]
    if more and not complete and budget.single_row_bytes > len(tail):
        # meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md
        extra_cap = min(remaining, budget.single_row_bytes) - len(tail)
        if extra_cap > 0:
            line = tail + handle.readline(extra_cap)
            if line.endswith(b"\n"):
                complete = line
                more = start + len(complete) < stop
            else:
                more = start + len(line) < stop
    if more and not complete:
        raise RecordReadBudgetError("a single complete source row exceeds the read budget")
    if end is not None and not more and start + len(complete) != end:
        raise SourceUnprovenError("the sealed range ends inside a source row")
    return complete, more


def read_jsonl(
    path: Path,
    cut: SourceCut,
    *,
    end: int | None,
    budget: ReadBudget,
    end_anchor: str | None = None,
    checkpoint: PrefixCheck | None = None,
    decode: CandidateDecoder = _record_candidate,
    skip_malformed: bool = False,
) -> FileBatch:
    try:
        with file_snapshot(path) as (handle, stamp):
            extent = (end, end_anchor) if end is not None and end_anchor is not None else None
            try:
                checked = _check_prefix(handle, stamp, cut, extent, checkpoint, budget)
            except SourceUnprovenError as exc:
                raise SourcePrefixError(str(exc)) from exc
            if not checked.complete:
                return FileBatch(cut, (), more=True, stamp=stamp, checkpoint=checked)
            _ = handle.seek(cut.position)
            data, more = _read_tail(handle, stamp[2], cut.position, end, budget)
            candidates, skipped = _candidates(
                cut.position, data, decode, skip_malformed=skip_malformed
            )
            next_cut = _extend(cut, data)
            checked = PrefixCheck(
                stamp, next_cut, checked.checked if extent is not None else next_cut, extent
            )
            repair = (
                RecordRepair(cut, skipped, "malformed complete source rows") if skipped else None
            )
            return FileBatch(next_cut, candidates, more, stamp, checked, repair=repair)
    except FileNotFoundError:
        if cut != ZERO_CUT or end not in (None, 0):
            raise SourceUnprovenError("a previously anchored source is missing") from None
        return FileBatch(cut, (), more=False, stamp=None)


def read_sealed_rows(
    path: Path, start: int, end: int, budget: ReadBudget
) -> tuple[tuple[SourceCandidate, ...], bool]:
    if probe(path) is None:
        raise FileNotFoundError(path)
    with path.open("rb") as handle:
        stamp = _file_stamp(fstat(handle.fileno()))
        _ = handle.seek(start)
        data, more = _read_tail(handle, stamp[2], start, end, budget)
        candidates, _ = _candidates(start, data, _record_candidate)
        return candidates, more


IDENTITY_PREFIX = "record-id:"
BYTES_PREFIX = "record-bytes:"


@dataclass(frozen=True, slots=True)
class RowWitness:
    fact_key: str
    content_digest: str
    source_offset: int


def record_identity(harness: str, row: Mapping[str, object]) -> str | None:
    if harness in ("claude_code", "codex") and isinstance(uid := row.get("uuid"), str) and uid:
        value = (uid,)
    elif harness == "codex":
        ordinal, payload = row.get("ordinal"), row.get("payload")
        if (
            row.get("type") == "response_item"
            and is_object_dict(payload)
            and isinstance(item := payload.get("id"), str)
            and item
        ):
            value = ("response_item", payload.get("type"), item)
        elif type(ordinal) is int and ordinal >= 0:
            value = ("ordinal", ordinal)
        else:
            return None
    elif harness == "antigravity" and type(step := row.get("step_index")) is int and step >= 0:
        value = (step, row.get("type"), row.get("created_at"))
    else:
        return None
    return IDENTITY_PREFIX + sha256(repr(value).encode()).hexdigest()


def record_fact_key(harness: str, candidate: SourceCandidate) -> str:
    return record_identity(harness, candidate.data) or record_bytes_key(candidate)


def record_bytes_key(candidate: SourceCandidate) -> str:
    return f"{BYTES_PREFIX}{candidate.key}:{candidate.content_digest}"


@dataclass(frozen=True, slots=True)
class ReanchorRequest:
    cursor: SourceCut
    floor: SourceExtent
    handoff_end: int
    pending_digests: Collection[str]


@dataclass(slots=True)
class _ReanchorEvidence:
    by_digest: dict[str, RowWitness]
    by_id: dict[str, RowWitness]
    pending_digests: Collection[str]
    pending_rows: dict[str, SourceCandidate] = field(default_factory=dict)
    recovered_ids: dict[str, tuple[str, str, int]] = field(default_factory=dict)

    @classmethod
    def from_witnesses(
        cls, witnesses: Collection[RowWitness], pending_digests: Collection[str]
    ) -> _ReanchorEvidence:
        digest_counts = Counter(row.content_digest for row in witnesses)
        return cls(
            {
                row.content_digest: row
                for row in witnesses
                if digest_counts[row.content_digest] == 1
            },
            {row.fact_key: row for row in witnesses if row.fact_key.startswith(IDENTITY_PREFIX)},
            pending_digests,
        )

    def match(
        self, harness: str, end: int, raw: bytes, row: Mapping[str, object]
    ) -> RowWitness | None:
        start = end - len(raw)
        digest = sha256(raw).hexdigest()
        identity = record_identity(harness, row)
        if digest in self.pending_digests:
            _ = self.pending_rows.setdefault(
                digest, SourceCandidate(str(start), start, digest, row, record_end=end)
            )
        matched_bytes = self.by_digest.get(digest)
        if matched_bytes is not None and identity is not None and identity not in self.by_id:
            _ = self.recovered_ids.setdefault(
                identity, (identity, digest, matched_bytes.source_offset)
            )
        return matched_bytes or self.by_id.get(identity or "")

    def is_new(self, harness: str, row: SourceCandidate) -> bool:
        identity = record_identity(harness, row.data)
        return row.content_digest not in self.by_digest and (
            identity is None or (identity not in self.by_id and identity not in self.recovered_ids)
        )


# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md
def reanchor_record(
    path: Path,
    source: ReanchorRequest,
    harness: str,
    witnesses: Collection[RowWitness],
    budget: ReadBudget,
    reason: str,
) -> tuple[FileBatch, dict[str, SourceCandidate]]:
    evidence = _ReanchorEvidence.from_witnesses(witnesses, source.pending_digests)
    last_witness = max((row.source_offset for row in witnesses), default=-1)
    with file_snapshot(path) as (handle, stamp):
        anchor, skipped = _find_reanchor(handle, source, harness, budget, last_witness, evidence)
    batch = read_jsonl(
        path,
        anchor,
        end=None,
        budget=budget,
        checkpoint=PrefixCheck(stamp, anchor, anchor, None),
        skip_malformed=True,
    )
    if batch.stamp != stamp:
        raise SourceUnprovenError("the source changed during re-anchoring")
    if batch.cut.position < source.handoff_end:
        raise SourceUnprovenError("re-anchoring would cross the historical handoff boundary")
    pending = {
        digest: row
        for digest, row in evidence.pending_rows.items()
        if row.record_end is not None and row.record_end <= anchor.position
    }
    if batch.repair is not None:
        skipped += batch.repair.skipped_bytes
    candidates, duplicate_facts = _recovered_tail(batch.candidates, evidence, harness)
    facts = (*evidence.recovered_ids.values(), *duplicate_facts)
    repair = RecordRepair(anchor, skipped, reason, facts)
    return replace(batch, candidates=candidates, repair=repair), pending


def _recovered_tail(
    candidates: tuple[SourceCandidate, ...],
    evidence: _ReanchorEvidence,
    harness: str,
) -> tuple[tuple[SourceCandidate, ...], tuple[tuple[str, str, int], ...]]:
    fresh: list[SourceCandidate] = []
    duplicate_facts: list[tuple[str, str, int]] = []
    for row in candidates:
        if evidence.is_new(harness, row):
            fresh.append(row)
        elif row.main_offset is not None:
            duplicate_facts.append((record_bytes_key(row), row.content_digest, row.main_offset))
    return tuple(fresh), tuple(duplicate_facts)


def _find_reanchor(
    handle: BufferedReader,
    source: ReanchorRequest,
    harness: str,
    budget: ReadBudget,
    last_witness: int,
    evidence: _ReanchorEvidence,
) -> tuple[SourceCut, int]:
    anchor = ZERO_CUT
    latest = -1
    skipped = 0
    skipped_at_anchor = 0
    for cursor, raw in _owned_lines(handle, source, budget):
        start = cursor.position - len(raw)
        decoded = rows_after(Position(0, start, 0, ""), raw)
        if not decoded:
            continue
        if (row := decoded[0].row) is None:
            skipped += max(0, min(cursor.position, source.cursor.position) - start)
            continue
        witness = evidence.match(harness, cursor.position, raw, row)
        if witness is not None and witness.source_offset > latest:
            latest = witness.source_offset
            anchor = cursor
            skipped_at_anchor = skipped
            if latest == last_witness:
                break
    if latest < 0:
        raise SourceUnprovenError("no committed source row proves a re-anchor boundary")
    return anchor, skipped_at_anchor + max(0, anchor.position - source.cursor.position)


def _owned_lines(
    handle: BufferedReader, source: ReanchorRequest, budget: ReadBudget
) -> Iterator[tuple[SourceCut, bytes]]:
    cursor = ZERO_CUT
    floor, floor_digest = source.floor
    floor_proved = floor == 0
    while raw := handle.readline(budget.single_row_bytes + 1):
        if len(raw) > budget.single_row_bytes:
            raise SourceUnprovenError("a re-anchor search row exceeds the read budget")
        if not raw.endswith(b"\n"):
            break
        start = cursor.position
        cursor = SourceCut(
            start + len(raw), cursor.ordinal + 1, extend_jsonl_anchor(cursor.anchor_digest, raw)
        )
        if cursor.position == floor:
            floor_proved = cursor.anchor_digest == floor_digest
        if floor_proved and start >= floor:
            yield cursor, raw
