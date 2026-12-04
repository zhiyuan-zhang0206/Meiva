# meiva:note
# The effect shell of the main-red watch: read the newest post-merge runs, hand their failures to
# `schedules/plans/main_red.py`, then do what the plan says -- open one card per confirmed red,
# close the cards whose red ended, and leave a heartbeat every round.
#
# Nothing here decides whether a red is real; that is the plan's judgement. This file owns the two
# things the plan cannot know: which runs were already read (a ledger per workflow, so a
# five-minute cadence does not re-download logs), and the state ledger that maps open reds to
# their GitHub Issues (`issue_number`).
#
# A round reads several streams and each read can fail on its own: a renamed or disabled workflow
# answers 404, a busy API answers 502. One unreadable stream becomes one named note and the round
# carries on, because raising would take the streams that did read down with it -- and, once the
# exception leaves the loop, the process that would have reported the failure next round as well.
# meiva:link schedules/README.md

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from base.host.boundary.json_values import is_object_dict
from schedules.plans.watch.junit_cases import CaseOutcome
from schedules.jobs.watch.main_red_review import (
    SUSPECT_WINDOW,
    CaseReader,
    backfill_reviews,
    review_run,
    first_suspect,
    no_opportunity_notes,
    suspect_rows,
)
from schedules.plans.watch.main_red import (
    FAILURE_TEST,
    FAILURE_UNNAMED,
    STATE_SUSPECTED,
    TIME_DEPENDENT_WORKFLOWS,
    Card,
    Entry,
    RunFacts,
    apply_run,
    card_body,
    card_title,
    fingerprint,
    liveness_alert,
)
from schedules.jobs.watch.main_red_blind import (
    BLIND_STREAMS,
    BLIND_STREAM_ROUNDS,
    BlindLedger,
    advance_blindness,
    load_blind,
    save_blind,
    stream_errors,
)

Compare = Callable[[str, str], tuple[str, ...]]

__all__ = [
    "ATTEMPT_GREEN",
    "ATTEMPT_HOLDS",
    "ATTEMPT_PENDING",
    "STATE_FILE",
    "AttemptOf",
    "Compare",
    "LivenessStream",
    "SlotLedger",
    "WatchState",
    "already_read",
    "first_suspect",
    "job_attempt_verdict",
    "listing_attempt",
    "load_state",
    "no_opportunity_notes",
    "round_line",
    "save_state",
    "suspect_rows",
    "watch_once",
]

STATE_FILE = "main-red-watch.json"


def _parse_issue_number(raw: object) -> int | None:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None


# meiva:note
# One workflow whose silence has to be reported: the label its note uses, how long it may stay
# quiet before that silence means the schedule stopped, and the command that closes the gap. The
# command is empty for a stream nobody has measured a dispatch of; the note then reports the
# silence and names no action rather than inventing one.
class LivenessStream(NamedTuple):
    label: str
    workflow: str
    stale_after: timedelta
    make_up: str | None = None


# meiva:note
# The state file's three maps, kept together so a caller cannot pass one where another belongs: the
# entries of the reds being tracked, the newest run read per workflow, and when this watch first
# saw each workflow at all.
# meiva:note
# What the slot check remembers between rounds: the gap its issue belongs to and that issue's
# number, so one missing slot stays one issue however many rounds notice it.
@dataclass(frozen=True)
class SlotLedger:
    gap_id: str | None = None
    issue_number: int | None = None
    # meiva:note
    # How many consecutive rounds could not read the slot leg at all. Without it a failing `gh`
    # looks exactly like a gate that keeps its schedule: the round stays alive, the heartbeat keeps
    # landing, and the thing that is not running is the judgement itself.
    unreadable_rounds: int = 0


# meiva:note
# `greens` keeps the recent successful runs per workflow, newest first. A newer green for the same
# SHA can retire a red before its rerun arrives, and a card uses the newest preceding full-suite
# green for its commit range.
@dataclass(frozen=True)
class WatchState:
    entries: Mapping[str, Entry]
    read_attempts: Mapping[str, Mapping[int, int]]
    first_seen: Mapping[str, str]
    started_at: str | None = None
    slot: SlotLedger = SlotLedger()
    greens: Mapping[str, tuple[RunFacts, ...]] = field(
        default_factory=dict[str, tuple[RunFacts, ...]]
    )
    # meiva:note
    # The window of blindness this watch is inside, if any. It lives here rather than in `slot`
    # because the two answer different questions: `slot` is about a schedule that stopped running,
    # this is about streams that cannot be read, and one can be true while the other is not.
    blind: BlindLedger = field(default_factory=BlindLedger)


# meiva:note
# The slot ledger is a boundary read: the file may predate it, carry a legacy `task_id` from
# before the GitHub Issues migration, or hold a value a hand edit broke. Legacy `task_id` values
# belong to a different ID space (retired Meiva tasks) and are intentionally ignored rather than
# mapped into `issue_number`, so recovery never closes an unrelated GitHub Issue.
def _load_slot(raw: object) -> SlotLedger:
    if not is_object_dict(raw):
        return SlotLedger()
    gap = raw.get("gap_id")
    rounds = raw.get("unreadable_rounds")
    return SlotLedger(
        gap_id=gap if isinstance(gap, str) else None,
        issue_number=_parse_issue_number(raw.get("issue_number")),
        unreadable_rounds=(
            rounds if isinstance(rounds, int) and not isinstance(rounds, bool) and rounds > 0 else 0
        ),
    )


# meiva:note
# The ledger keeps the highest read attempt per run. Retain more run IDs than a
# listing page so a new run cannot hide the rerun of an older one still on that page.
_RETAINED_RUNS = 100


def already_read(run_id: int, attempt: int, seen: Mapping[int, int]) -> bool:
    return attempt <= seen.get(run_id, 0)


# meiva:note
# Which attempt a listing row says it is. `run_attempt` is the only field that moves when a run is
# re-run -- the id and `created_at` do not -- so reading it wrongly is the same as not reading it at
# all, and it is read once here instead of at each call site. A row that carries no attempt (or a
# value that is not a positive integer) means the first attempt, which is what every run is.
def listing_attempt(item: Mapping[str, object]) -> int:
    raw = item.get("run_attempt")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return 1


# meiva:note
# What a re-run may say about a claim. Only `success` withdraws it: `failure`, `cancelled` and a job
# that is missing from the newest attempt all leave the claim standing, because "there is a newer
# attempt" is not "the newer attempt is green" (405, 2026-11-08). An attempt that has not concluded
# settles nothing this round -- opening a card on it would report a red the re-run may still clear,
# and withdrawing the claim on it would answer "safe" from a fact nobody has yet.
ATTEMPT_GREEN = "green"
ATTEMPT_HOLDS = "holds"
ATTEMPT_PENDING = "pending"


# meiva:note
# `job_attempt_verdict` answers about one job among one attempt's jobs, and returns the verdict
# together with what it actually read -- the conclusion, or that the job was not listed. The second
# half is what lets a round line say which conclusion suppressed a card instead of only that it did.
def job_attempt_verdict(jobs: Sequence[Mapping[str, object]], job_name: str) -> tuple[str, str]:
    for job in jobs:
        if not is_object_dict(job) or job.get("name") != job_name:
            continue
        conclusion = job.get("conclusion")
        if not isinstance(conclusion, str) or not conclusion:
            return ATTEMPT_PENDING, "no conclusion yet"
        return (ATTEMPT_GREEN if conclusion == "success" else ATTEMPT_HOLDS), conclusion
    return ATTEMPT_HOLDS, "missing from that attempt"


def load_state(path: Path) -> WatchState:
    if not path.exists():
        return WatchState({}, {}, {})
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = {
        name: Entry(
            fingerprint=name,
            state=value["state"],
            first_seen_sha=value["first_seen_sha"],
            first_seen_at=datetime.fromisoformat(value["first_seen_at"]),
            last_red_sha=value["last_red_sha"],
            last_red_at=datetime.fromisoformat(value["last_red_at"]),
            red_count=int(value["red_count"]),
            last_green_sha=value.get("last_green_sha"),
            last_green_at=(
                datetime.fromisoformat(value["last_green_at"])
                if value.get("last_green_at")
                else None
            ),
            # meiva:note
            # Legacy state files carry `task_id` from the retired task tracker. Those
            # integers are Meiva task ids, never GitHub Issue numbers, so they are ignored here
            # rather than copied into `issue_number`.
            issue_number=_parse_issue_number(value.get("issue_number")),
            # meiva:note
            # A ledger written before the class existed carries no `kind`; those entries were all
            # named cases, which is the default, so an upgrade never re-reads an old red as new.
            kind=value.get("kind") or FAILURE_TEST,
            # meiva:note
            # Absent in a ledger written before the field: that entry keeps no job, and the attempt
            # gate skips it rather than guess which job its red belonged to.
            job=value.get("job") or "",
            # meiva:note
            # Absent in a ledger written before the field: such an entry names no run, and the
            # re-check that closes an open card skips it instead of asking about an older one.
            run_id=int(value.get("run_id") or 0),
            opportunities=int(value.get("opportunities") or 0),
            review_run_id=int(value.get("review_run_id") or 0),
            review_outcome=CaseOutcome(value["review_outcome"])
            if value.get("review_outcome")
            else None,
            review_detail=value.get("review_detail") or "",
            # meiva:note
            # A ledger written before the field existed holds full-suite reds (the push gate's were
            # the only partial ones), so the default keeps an upgrade from re-reading an old red as
            # something only its own lane may retire.
            covers_full_suite=bool(value.get("covers_full_suite", True)),
            artifact_candidates=tuple(
                name for name in value.get("artifact_candidates", ()) if isinstance(name, str)
            ),
            artifact_note=value.get("artifact_note") or "",
        )
        for name, value in raw.get("entries", {}).items()
    }
    return WatchState(
        entries=entries,
        read_attempts={
            workflow: {int(run_id): attempt for run_id, attempt in seen.items()}
            for workflow, seen in raw.get("read_attempts", {}).items()
        },
        first_seen=dict(raw.get("first_seen", {})),
        started_at=raw.get("started_at"),
        slot=_load_slot(raw.get("slot")),
        greens={
            workflow: tuple(
                RunFacts(
                    workflow,
                    value["head_sha"],
                    datetime.fromisoformat(value["created_at"]),
                    "success",
                    (),
                    covers_full_suite=value["covers_full_suite"],
                    run_id=value["run_id"],
                    attempt=value["attempt"],
                    green_jobs=tuple(jobs) if (jobs := value["green_jobs"]) is not None else None,
                )
                for value in values
            )
            for workflow, values in raw.get("successful_runs", {}).items()
        },
        blind=load_blind(raw.get("blind")),
    )


def save_state(path: Path, state: WatchState) -> None:
    payload = {
        "entries": {
            name: {
                "state": entry.state,
                "first_seen_sha": entry.first_seen_sha,
                "first_seen_at": entry.first_seen_at.isoformat(),
                "last_red_sha": entry.last_red_sha,
                "last_red_at": entry.last_red_at.isoformat(),
                "red_count": entry.red_count,
                "last_green_sha": entry.last_green_sha,
                "last_green_at": entry.last_green_at.isoformat() if entry.last_green_at else None,
                "issue_number": entry.issue_number,
                "kind": entry.kind,
                "job": entry.job,
                "run_id": entry.run_id,
                "opportunities": entry.opportunities,
                "review_run_id": entry.review_run_id,
                "review_outcome": entry.review_outcome.value if entry.review_outcome else None,
                "review_detail": entry.review_detail,
                "covers_full_suite": entry.covers_full_suite,
                "artifact_candidates": list(entry.artifact_candidates),
                "artifact_note": entry.artifact_note,
            }
            for name, entry in state.entries.items()
        },
        "read_attempts": {workflow: dict(seen) for workflow, seen in state.read_attempts.items()},
        "first_seen": dict(state.first_seen),
        "started_at": state.started_at,
        "successful_runs": {
            workflow: [
                {
                    "head_sha": run.head_sha,
                    "created_at": run.created_at.isoformat(),
                    "run_id": run.run_id,
                    "attempt": run.attempt,
                    "covers_full_suite": run.covers_full_suite,
                    "green_jobs": run.green_jobs,
                }
                for run in runs
            ]
            for workflow, runs in state.greens.items()
        },
        "slot": {
            "gap_id": state.slot.gap_id,
            "issue_number": state.slot.issue_number,
            "unreadable_rounds": state.slot.unreadable_rounds,
        },
        "blind": save_blind(state.blind),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )


# meiva:note
# The commit a card points at, subject first: a reader of the card has to know which merge to look
# at, and a sha alone sends them to `git log` before they can tell whether it is theirs.
def _commit_line(head: str, title: str) -> tuple[str, ...]:
    if not head:
        return ()
    short = head[:10]
    return (f"{short} {title}" if title else short,)


# meiva:note
# The card's heading promises a range -- last green to latest red -- and one commit under it tells
# a reader the change that broke them is not in the list. So the round asks for the commits between
# the two whenever the last green is known, and keeps the red run's own line only as the fallback.
# A range that could not be read is reported as that, in the round's notes; it is never filled in
# from what the round happens to hold.
def _candidate_commits(
    head: str, title: str, compare: Compare | None, base: str | None
) -> tuple[tuple[str, ...], str | None]:
    if compare is None or not base or not head:
        return _commit_line(head, title), None
    span = f"{base[:10]}..{head[:10]}"
    try:
        commits = compare(base, head)
    except Exception as exc:
        return _commit_line(head, title), f"compare {span} unreadable: {type(exc).__name__}: {exc}"
    if not commits:
        return _commit_line(head, title), f"compare {span} named no commit"
    return commits, None


# meiva:note
# The card one confirmed red opens, together with the note its range collection owes the round.
# `base` is the newest green the watch has seen for the workflow; naming it on the entry is what
# turns the card's "Last green" line from a dash into the commit the range starts at.
def _confirmed_card(
    entry: Entry, run: RunFacts, compare: Compare | None, greens: tuple[RunFacts, ...]
) -> tuple[Card, str | None]:
    time_dependent = run.workflow in TIME_DEPENDENT_WORKFLOWS
    base = next(
        (
            green
            for green in greens
            if green.covers_full_suite and green.position < entry.last_red_position
        ),
        None,
    )
    same_run = run.position == entry.last_red_position
    candidates, note = _candidate_commits(
        entry.last_red_sha,
        run.head_title if same_run else "",
        None if time_dependent else compare,
        base.head_sha if base else None,
    )
    named = (
        replace(entry, last_green_sha=base.head_sha, last_green_at=base.created_at)
        if base and not time_dependent
        else entry
    )
    job_names = (entry.job,) if entry.job else ()
    if time_dependent and same_run:
        job_names = tuple(
            sorted(
                {
                    failure.job
                    for failure in run.failures
                    if fingerprint(run.workflow, failure.test_id) == entry.fingerprint
                }
            )
        )
    return (
        Card(
            named.fingerprint,
            card_title(named),
            card_body(
                named,
                latest_url=run.html_url if same_run else None,
                job_names=job_names
                if time_dependent
                else (run.job_names if same_run else job_names),
                candidate_commits=candidates,
            ),
            # meiva:note
            # This red's own start, not the sha: a test that goes red again after a green is a new
            # occurrence of the same fingerprint, and the old card's key must not claim it.
            episode=named.first_seen_at.isoformat(),
        ),
        note,
    )


def round_line(
    *, entries: int, confirmed: int, infra: int, notes: tuple[str, ...], unnamed: int = 0
) -> str:
    # meiva:note
    # `unnamed` is the count that watches the watch: a class-mapping that keeps missing steps shows
    # up here as a number that grows, because a repeat of a shape already on a card only increments
    # its count and produces no second card. A flat zero says the mappings still cover what fails.
    head = f"fingerprints={entries} confirmed={confirmed} infra={infra} unnamed={unnamed}"
    return head if not notes else f"{head} | " + " | ".join(notes)


# meiva:note
# One run's newest attempt, read as `(attempt number, that attempt's jobs)`. The read lives with the
# other `gh` calls; the judgement on what it returns lives here, where a test can hand it values.
AttemptOf = Callable[[int], tuple[int, tuple[Mapping[str, object], ...]]]


# meiva:note
# The gate a re-run earned (task #6488, 405 2026-11-08): a card is opened only while the job that
# reported the red is still red in the newest attempt of its own run. This is the case that made it
# necessary -- `e2e full matrix (1/4)` failed in attempt 1, attempt 2 cleared it thirty minutes
# later, and the card had been opened in between; the aggregate `e2e gate` job was green in that
# same attempt 2 while shard 3 stayed red, which is why the question is asked per job and never of
# the run's own conclusion.
#
# It answers `ATTEMPT_HOLDS` whenever it cannot know better -- no port, no job on the entry, no run
# id, or an attempt that could not be read -- so the one thing able to suppress a card is a green
# somebody actually read. The round line carries the decision either way, so a gate that never runs
# (an entry from a ledger that predates the field) is visible rather than silently absent.
def _attempt_decision(entry: Entry, attempt_of: AttemptOf | None, notes: list[str]) -> str:
    if attempt_of is None or not entry.job or not entry.run_id:
        return ATTEMPT_HOLDS
    try:
        attempt, jobs = attempt_of(entry.run_id)
    except Exception as exc:
        notes.append(f"attempt of run {entry.run_id} unreadable: {type(exc).__name__}: {exc}")
        return ATTEMPT_HOLDS
    verdict, seen = job_attempt_verdict(jobs, entry.job)
    if verdict == ATTEMPT_HOLDS:
        if attempt > 1:
            notes.append(f"{entry.fingerprint}: {entry.job} attempt {attempt} {seen}")
        return ATTEMPT_HOLDS
    if verdict == ATTEMPT_GREEN:
        notes.append(
            f"{entry.fingerprint}: {entry.job} attempt {attempt} green, claim withdrawn, no card"
        )
    else:
        notes.append(f"{entry.fingerprint}: {entry.job} attempt {attempt} {seen}, card waits")
    return verdict


# meiva:note
# The other half of the same gate (task #6488). A card opened before its run was re-run has no exit
# that a re-run can reach: `apply_run` retires it on a *later green run*, and a card whose red was
# cleared by attempt 2 of its own run can wait for a green run that may never come -- exactly the
# "no exit" the task is about. So every round asks the run each open card stands on, and closes the
# card when that job's newest attempt is green. A card that is still red, an attempt in progress, an
# unreadable attempt, and an entry that names no run all leave it open: only a green closes it.
def _recheck_open_cards(
    entries: dict[str, Entry],
    attempt_of: AttemptOf | None,
    close_card: Callable[[int, str], None],
    notes: list[str],
) -> int:
    if attempt_of is None:
        return 0
    closed = 0
    for entry in list(entries.values()):
        if entry.state == STATE_SUSPECTED or entry.review_run_id:
            continue
        if entry.issue_number is None or not entry.job or not entry.run_id:
            continue
        try:
            attempt, jobs = attempt_of(entry.run_id)
        except Exception as exc:
            notes.append(f"attempt of run {entry.run_id} unreadable: {type(exc).__name__}: {exc}")
            continue
        verdict, _seen = job_attempt_verdict(jobs, entry.job)
        if verdict != ATTEMPT_GREEN:
            continue
        close_card(
            entry.issue_number,
            f"red ended: {entry.job} passed in attempt {attempt} of run {entry.run_id}",
        )
        del entries[entry.fingerprint]
        closed += 1
        notes.append(f"closed issue #{entry.issue_number}: {entry.job} attempt {attempt} green")
    return closed


# meiva:note
# How many suspect rows the round event carries, and how many of them the round line spells out.
# The event is persisted, so it can afford the list; the line is read by humans in a log, so it says
# the first few and counts the rest. Both caps are reported rather than silently applied: a
# truncated list with no count reads as "this is all of them".
# meiva:note
# One run's effects, kept out of the round so the round stays a loop over streams: what a run does
# to the ledger is apply the verdict, keep the newest green, and act on the cards it confirms or
# closes. `unnamed` is the count of reds the round could not put a name on -- a repeat of a shape
# already on a card only increments it, so this number is the only place a stale mapping shows.
def _apply_one_run(
    entries: dict[str, Entry],
    run: RunFacts,
    *,
    greens: dict[str, tuple[RunFacts, ...]],
    compare: Compare | None,
    open_card: Callable[[Card], int],
    close_card: Callable[[int, str], None],
    notes: list[str],
    attempt_of: AttemptOf | None = None,
    preserve_suspects: bool = False,
) -> tuple[dict[str, Entry], int, int, int]:
    workflow_greens = greens.get(run.workflow, ())
    if run.conclusion == "success" and run.head_sha:
        greens[run.workflow] = tuple(
            sorted((*workflow_greens, run), key=lambda green: green.attempt_position, reverse=True)[
                :_RETAINED_RUNS
            ]
        )
    plan = apply_run(
        entries,
        run,
        preserve_suspects=preserve_suspects,
        recent_greens=(green for workflow_runs in greens.values() for green in workflow_runs),
    )
    entries = dict(plan.entries)
    if run.attempt > 1 and run.conclusion == "failure" and run.previous_failed_jobs is None:
        notes.append(f"run {run.run_id} attempt {run.attempt - 1}: failed jobs unreadable")
    infra = sum(1 for note in plan.notes if "infra on" in note)
    unnamed = sum(1 for failure in run.failures if failure.kind == FAILURE_UNNAMED)
    opened = 0
    for entry in plan.confirmed:
        if entry.issue_number is not None:
            continue
        decision = _attempt_decision(entry, attempt_of, notes)
        if decision == ATTEMPT_PENDING:
            continue
        if decision == ATTEMPT_GREEN:
            # meiva:note
            # The claim is withdrawn, so the entry goes with it: nothing is left to card, and a
            # later red of the same case is a new sighting rather than a second strike earned by a
            # run whose own re-run said it passed.
            entries.pop(entry.fingerprint, None)
            continue
        card, candidate_note = _confirmed_card(entry, run, compare, workflow_greens)
        if candidate_note is not None:
            notes.append(candidate_note)
        issue_number = open_card(card)
        entries[entry.fingerprint] = replace(entries[entry.fingerprint], issue_number=issue_number)
        opened += 1
        notes.append(f"opened issue #{issue_number} for {entry.fingerprint}")
    for issue_number in plan.closes:
        close_card(issue_number, "red ended: resolved by a green run")
        notes.append(f"closed issue #{issue_number}")
    return entries, opened, infra, unnamed


# meiva:note
# Adds this round's read runs to each suspect's chance count. The count is what makes "suspected with
# no exit" sayable: a suspect that has never been followed by a completed run of its own workflow is
# waiting on a decision nobody is going to make. Only runs *after* `first_seen_at` count -- the run
# that first reported the red is the sighting itself, not a second chance to look at it.
def _charge_opportunities(
    entries: dict[str, Entry], workflow: str, runs: Sequence[RunFacts]
) -> None:
    for name, entry in entries.items():
        if entry.state != STATE_SUSPECTED or entry.workflow != workflow:
            continue
        fresh = sum(1 for run in runs if run.created_at > entry.first_seen_at)
        if fresh:
            entries[name] = replace(entry, opportunities=entry.opportunities + fresh)


# meiva:note
# Each liveness stream's silence, priced: how many the round could not judge at all and the lines it
# owes for those. Separate from the run reading because it answers the other half of the question --
# a stream that reads fine but never runs is silent, not unreadable, and the round reports both.
def _silence_notes(
    liveness: tuple[LivenessStream, ...],
    last_start: Callable[[str], datetime | None],
    now: datetime,
    first_seen: Mapping[str, str],
) -> tuple[int, tuple[str, ...]]:
    silent = 0
    notes: list[str] = []
    for stream in liveness:
        try:
            started = last_start(stream.workflow)
        except Exception as exc:
            notes.append(f"stream {stream.workflow} unreadable: {type(exc).__name__}: {exc}")
            silent += 1
            continue
        alert = liveness_alert(
            stream.label,
            started,
            now,
            stale_after=stream.stale_after,
            since=datetime.fromisoformat(first_seen[stream.workflow]),
            make_up=stream.make_up,
        )
        if alert is not None:
            notes.append(alert)
            silent += 1
    return silent, tuple(notes)


def _retained(seen: Mapping[int, int]) -> dict[int, int]:
    return {run_id: seen[run_id] for run_id in sorted(seen, reverse=True)[:_RETAINED_RUNS]}


def _open_ledger(
    state: WatchState, now: datetime, window: timedelta, notes: list[str]
) -> tuple[dict[str, Entry], datetime]:
    entries = dict(state.entries)
    for name, entry in state.entries.items():
        if (
            entry.state == STATE_SUSPECTED
            and entry.issue_number is None
            and entry.first_seen_at < now - window
        ):
            del entries[name]
            notes.append(
                f"dropped stale suspect {name} (first seen {entry.first_seen_at.isoformat()}, "
                f"older than {window}): no card, a red that is still there is suspected afresh"
            )
    return entries, datetime.fromisoformat(state.started_at) if state.started_at else now


def _settle_history(
    workflow: str,
    seen: dict[int, int],
    runs: Sequence[RunFacts],
    started: datetime,
    notes: list[str],
) -> tuple[RunFacts, ...]:
    history = [
        run
        for run in runs
        if run.created_at < started and not already_read(run.run_id, run.attempt, seen)
    ]
    for run in history:
        seen[run.run_id] = max(seen.get(run.run_id, 0), run.attempt)
    if history:
        notes.append(
            f"stream {workflow}: {len(history)} runs older than this ledger ({started.isoformat()}) "
            "recorded as read, none judged"
        )
    return tuple(run for run in runs if run.created_at >= started)


def watch_once(
    *,
    state_path: Path,
    now: datetime,
    fetch: Callable[[str, Mapping[int, int]], tuple[RunFacts, ...]],
    last_start: Callable[[str], datetime | None],
    open_card: Callable[[Card], int],
    close_card: Callable[[int, str], None],
    emit: Callable[[Mapping[str, object]], None],
    workflows: tuple[str, ...],
    liveness: tuple[LivenessStream, ...],
    compare: Compare | None = None,
    attempt_of: AttemptOf | None = None,
    notify: Callable[[str], None] | None,
    read_case: CaseReader | None = None,
    review_history: Callable[[str], tuple[RunFacts, ...]] | None = None,
    blind_min_streams: int = BLIND_STREAMS,
    blind_stream_rounds: int = BLIND_STREAM_ROUNDS,
    suspect_window: timedelta = SUSPECT_WINDOW,
) -> str:
    state = load_state(state_path)
    notes: list[str] = []
    entries, started = _open_ledger(state, now, suspect_window, notes)
    read_attempts, greens = dict(state.read_attempts), dict(state.greens)
    first_seen = {
        **dict.fromkeys((*workflows, *(stream.workflow for stream in liveness)), now.isoformat()),
        **state.first_seen,
    }
    stale = 0
    opened = infra = unnamed = 0
    # meiva:note
    # What this round could not read, and what each stream answered when it could. The first is
    # what the blindness card is made of; the second is how the round that reads a stream again
    # learns whether the interval it missed was actually covered.
    failed: dict[str, str] = {}
    runs_read: dict[str, tuple[RunFacts, ...]] = {}
    for workflow in workflows:
        seen = dict(read_attempts.get(workflow, {}))
        try:
            runs = fetch(workflow, seen)
        except Exception as exc:
            failed[workflow] = f"{type(exc).__name__}: {exc}"
            notes.append(f"stream {workflow} unreadable: {type(exc).__name__}: {exc}")
            stale += 1
            continue
        runs = _settle_history(workflow, seen, runs, started, notes)
        applied: list[RunFacts] = []
        for run in reversed(runs):
            if already_read(run.run_id, run.attempt, seen):
                continue
            seen[run.run_id] = run.attempt
            applied.append(run)
            before_run = dict(entries)
            entries, run_opened, run_infra, run_unnamed = _apply_one_run(
                entries,
                run,
                greens=greens,
                compare=compare,
                open_card=open_card,
                close_card=close_card,
                notes=notes,
                attempt_of=attempt_of,
                preserve_suspects=read_case is not None,
            )
            if read_case is not None:
                review_run(before_run, entries, run, read_case, open_card, close_card, notes)
            opened += run_opened
            infra += run_infra
            unnamed += run_unnamed
        runs_read[workflow] = tuple(applied)
        if read_case is None:
            _charge_opportunities(entries, workflow, tuple(applied))
        elif review_history is not None:
            backfill_reviews(
                entries,
                workflow,
                started,
                review_history,
                read_case,
                open_card,
                close_card,
                notes,
                seen_attempts=seen,
            )
        read_attempts[workflow] = _retained(seen)
    silent, silence = _silence_notes(liveness, last_start, now, first_seen)
    stale += silent
    notes.extend(silence)
    # meiva:note
    # After the runs are applied and before the state is written, so a card this round closed is not
    # persisted as open. A card opened this same round is asked about again here, and that repeat is
    # deliberate: it is a fresh read of a live attempt, so it can only close a card on a green that
    # landed between the two reads -- never keep one open that the gate would have suppressed.
    _recheck_open_cards(entries, attempt_of, close_card, notes)
    rows, dropped = suspect_rows(entries, now=now)
    notes.extend(no_opportunity_notes(rows))
    newcomer = first_suspect(state.entries, entries)
    if newcomer is not None and notify is not None:
        notify(
            f"first suspected red on the main-red watch: {newcomer.fingerprint}, first seen "
            f"{newcomer.first_seen_at.isoformat()} in run {newcomer.run_id}. It has "
            f"{newcomer.opportunities} re-check opportunities so far. This is the trigger for the "
            f"JUnit half of task #6488."
        )
    blind, blind_notes = advance_blindness(
        state.blind,
        now=now,
        workflows=workflows,
        unreadable=failed,
        runs_read=runs_read,
        open_card=open_card,
        close_card=close_card,
        min_streams=blind_min_streams,
        stream_rounds=blind_stream_rounds,
    )
    notes.extend(blind_notes)
    # meiva:note
    # `replace`, never a fresh `WatchState(...)`: this line used to rebuild the state from the maps
    # it happened to name, which silently reset the slot ledger every round -- the slot card then
    # met a `task_id` of None on the round that should have closed it. A map that vanishes on the
    # round that needs it is a memory that looks like it works.
    save_state(
        state_path,
        replace(
            state,
            entries=entries,
            read_attempts=read_attempts,
            first_seen=first_seen,
            started_at=started.isoformat(),
            greens=greens,
            blind=blind,
        ),
    )
    emit(
        {
            "rounds": 1,
            "fingerprints": len(entries),
            "confirmed": opened,
            "infra": infra,
            "stale": stale,
            "unnamed": unnamed,
            "suspects": rows,
            "suspects_dropped": dropped,
            "unreadable": len(failed),
            "stream_errors": stream_errors(failed),
        }
    )
    return round_line(
        entries=len(entries),
        confirmed=opened,
        infra=infra,
        notes=tuple(notes),
        unnamed=unnamed,
    )
