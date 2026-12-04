# meiva:note
# The main-red watch: every five minutes, read the newest post-merge runs of `main` and turn a
# red that no green run explains into one card for the P0 lead.
#
# It exists because the queue that used to verify a merged tree is gone (retired 2026-11-01) and
# `ci.yml` runs on no push to `main`: the `release-gate` verification of every merge (and its
# six-hourly cron), the nightly duration refresh and the nightly full run of `ci.yml` are the
# evidence that `main` is green, and on 2026-11-01 both scheduled runs of the gate went red without
# anyone seeing them. A red page is
# not a signal nobody is watching for; it is no signal at all.
#
# The decision lives in `schedules/plans/main_red.py` and the effects in
# `schedules/jobs/main_red_watch.py`; this entry only supplies the cluster's own values.
# meiva:link schedules/README.md

import os
import shutil
import subprocess
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import meiva
from base.clock import Deadline, SYSTEM_TIMERS
from base.daemon.schedules.inputs import ScheduleInputs
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.config import settings
from base.paths.home import resolve_meiva_home
from schedules.jobs.entry import open_schedule_entry
from schedules.jobs.watch.api_read import read_api, read_attempt_jobs, read_previous_failed_jobs
from schedules.jobs.watch.main_red_issues import GithubIssueTracker
from schedules.jobs.watch.main_red_slot import slot_round
from schedules.jobs.watch.release_gate_reads import is_main_run, read_scheduled_starts
from schedules.jobs.watch.main_red_junit import JunitReader
from schedules.jobs.watch.main_red_watch import (
    LivenessStream,
    already_read,
    STATE_FILE,
    listing_attempt,
    watch_once,
)
from schedules.jobs.telemetry_event import emit_system_event
from schedules.plans.watch.main_red import (
    FAILURE_CHECK,
    FAILURE_TEST,
    FAILURE_UNNAMED,
    JunitEvidence,
    parse_failures,
    AUDIT_CHECK_STEPS,
    Failure,
    NIGHTLY_STALE_AFTER,
    RunFacts,
    WEEKLY_STALE_AFTER,
)
from schedules.plans.watch.junit import ArtifactMatch, failing_case_ids, match_artifact
from schedules.plans.watch.junit_publications import attempt_started_at, current_publications
from schedules.plans.watch.workflow_graph import downstream_failing_jobs
from schedules.plans.watch.release_gate_slot import RELEASE_GATE_SLOT_CADENCE, SlotFacts

RunProcess = Callable[..., subprocess.CompletedProcess[str]]

CRON = "*/5 * * * *"
_FETCH_PAGE = 30
_PROCESS_NAME = "main-red-watch"
_EVENT_NAME = "main_red_watch_round"
_RELEASE_GATE = "release-gate.yml"
_NIGHTLY = "refresh-test-durations.yml"
_CI_NIGHTLY = "ci.yml"
_SCHEDULED_AUDITS = "scheduled-audits.yml"
_MODEL_PRICING = "update-model-pricing.yml"
_BRANCH_PROTECTION = "audit-branch-protection.yml"
_RANDOM_ORDER = "random-order.yml"
_CLOCK_SHIFT = "clock-shift.yml"
# meiva:note
# The workflows that exist only to raise an alarm: no pull request waits on them and nothing else
# reads their result, so a red run is already the finding and the watch is its only reader. Every
# red it can name opens a card on first sight (`FAILURE_CHECK`): the two-strike wait exists to tell
# a flaky test from a broken one, and none of these has a flaky test to tell apart - the random
# order run is the one that finds order-dependent tests, which by nature do not fail twice under
# two seeds. They stay out of `_FULL_SUITE_WORKFLOWS`: a green random-order run must not close a
# card for a test that fails only in some order, and each card closes on its own job's green.
_ALARM_WORKFLOWS = frozenset(
    {_SCHEDULED_AUDITS, _MODEL_PRICING, _BRANCH_PROTECTION, _RANDOM_ORDER, _CLOCK_SHIFT}
)
# meiva:note
# The jobs inside a workflow that run part of the tree rather than the population. A failure they
# report is not full-suite evidence even though the run it arrived in is: `ci.yml`'s nightly verdict
# includes the macOS data-plane job, and a red there is retired only by that job's own green -
# otherwise the next Linux nightly, which never collected those tests, would close the card while
# the red stood (2026-11-08, #8659/#8660). Keyed by job name because that is what a failed run
# reports: the run's jobs are the only record of which part of the tree a failure came from.
_PARTIAL_JOBS = frozenset({"data plane (macOS)"})
# meiva:note
# Only a workflow that runs the whole population may close a red; the push gate runs two checks,
# so its green run says nothing about the test a nightly run found. Reading it as verdict enough
# would close cards for failures nobody fixed. The macOS lane is the third shape: its green says
# its own tests pass, so it neither closes another stream's card nor opens one for a host it never
# touched - its reds are confirmed and closed against the full-suite runs like everything else.
_FULL_SUITE_WORKFLOWS = frozenset({_RELEASE_GATE, _NIGHTLY, _CI_NIGHTLY})
_REPORT_AGENT = 405
_COPY_AGENT = 1818
_ENV_REPORT_AGENT = "MEIVA_MAIN_RED_REPORT_AGENT"
_REPO = "zhiyuan-zhang0206/Meiva"
# meiva:note
# `ci.yml` also runs on every pull request, so its runs must be narrowed to the default branch:
# a red pull-request run is that pull request's business, and reading it here would open cards
# against `main` for a branch nobody merged.
_PR_RUNNING_WORKFLOWS = frozenset({_CI_NIGHTLY, _RELEASE_GATE, _CLOCK_SHIFT})


def _state_path(home: Path) -> Path:
    current = Path("state.json")
    legacy = home / "run" / STATE_FILE
    if not current.exists() and legacy.is_file():
        shutil.copy2(legacy, current)
    return current


def _artifacts_path() -> Path:
    return Path("artifacts")


def _runs_path(workflow: str, page: int) -> str:
    # meiva:note
    # A branch filter reduces the page; _workflow_runs verifies the source of each row.
    branch = "&branch=main" if workflow in _PR_RUNNING_WORKFLOWS else ""
    return f"repos/{_REPO}/actions/workflows/{workflow}/runs?per_page={page}{branch}"


def _workflow_runs(
    workflow: str, page: int, run_process: RunProcess
) -> tuple[dict[str, object], ...]:
    import json

    listing: object = json.loads(_api(_runs_path(workflow, page), run_process))
    rows = listing.get("workflow_runs") if is_object_dict(listing) else None
    if not is_object_list(rows):
        raise ValueError(f"{workflow} listing has no workflow_runs array")
    return tuple(
        item
        for item in rows
        if is_object_dict(item)
        and (workflow not in _PR_RUNNING_WORKFLOWS or is_main_run(item, _REPO, "main"))
    )


# meiva:note
# The lead the cards belong to. A site that reports elsewhere sets the variable; a value that is
# not a positive id stops the round naming the variable instead of opening cards into nothing.
def report_agent_from_environ(environ: Mapping[str, str]) -> int:
    raw = environ.get(_ENV_REPORT_AGENT, "").strip()
    if not raw:
        return _REPORT_AGENT
    try:
        agent_id = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{_ENV_REPORT_AGENT} must be a numeric agent id") from exc
    if agent_id <= 0:
        raise RuntimeError(f"{_ENV_REPORT_AGENT} must be a positive agent id")
    return agent_id


# meiva:note
# The watch reads GitHub through one function, so the retry policy has one owner: `read_api`
# delegates to the CI scripts' transport, which retries a transient answer within a fixed budget and
# then fails naming the endpoint and the number of attempts it took. A bare `subprocess.run` here
# would put a second answer to "how many times is a 502 worth retrying" in the repository.
def _api(path: str, run_process: RunProcess) -> str:
    return read_api(path, run_process=run_process, timers=SYSTEM_TIMERS)


# meiva:note
# The steps of a job that reported `failure`. The watch names the one that failed when it is a
# check of the push gate, so a red says which check, not only which job.
def _failed_step_names(job: Mapping[str, object]) -> tuple[str, ...]:
    steps = job.get("steps")
    if not is_object_list(steps):
        return ()
    names: list[str] = []
    for step in steps:
        if is_object_dict(step) and step.get("conclusion") == "failure":
            name = step.get("name")
            if isinstance(name, str):
                names.append(name)
    return tuple(names)


def _job_log(job_id: int, run_process: RunProcess) -> str:
    result = run_process(
        ["gh", "api", "--method", "GET", f"repos/{_REPO}/actions/jobs/{job_id}/logs"],
        capture_output=True,
        text=True,
        timeout=180,
    )
    return result.stdout if result.returncode == 0 else ""


# meiva:note
# The workflow definition at the commit the run executed, so `needs` describes the graph that run
# actually used rather than the tree checked out here. An unreadable file yields "": the plan then
# folds no failure, which reports every job instead of dropping one -- the cheap direction.
def _workflow_text(workflow: str, sha: str, run_process: RunProcess) -> str:
    import base64
    import binascii
    import json

    if not sha:
        return ""
    try:
        payload = json.loads(
            _api(f"repos/{_REPO}/contents/.github/workflows/{workflow}?ref={sha}", run_process)
        )
    except (RuntimeError, ValueError):
        return ""
    content = payload.get("content") if is_object_dict(payload) else None
    if not isinstance(content, str):
        return ""
    try:
        return base64.b64decode(content).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


# meiva:note
# One job's red, from the log first and from the run's JUnit artifact only when the log named
# nothing (task #6487). The artifact leg is the second read because it costs a download and an
# unzip: a log that already said `FAILED path::case` has told the whole story. Both routes spell a
# case the same way, so the fingerprint a red gets does not depend on which one answered.
def _job_failures(
    job: Mapping[str, object],
    *,
    run_id: int,
    attempt: int,
    check_steps: frozenset[str],
    scratch: Path,
    run_process: RunProcess,
) -> tuple[Failure, ...]:
    job_id = job.get("id")
    if not isinstance(job_id, int):
        return ()
    raw_name = job.get("name")
    job_name = raw_name if isinstance(raw_name, str) else ""
    log = _job_log(job_id, run_process)
    failed_steps = _failed_step_names(job)
    from_log = parse_failures(
        log[-400_000:],
        job_name=job_name,
        suite_step_failed=True,
        failed_steps=failed_steps,
        check_steps=check_steps,
    )
    if from_log and all(failure.kind != FAILURE_UNNAMED for failure in from_log):
        return from_log
    case_ids, match = junit_case_ids(run_id, job_name, scratch, run_process, attempt=attempt)
    return parse_failures(
        log[-400_000:],
        job_name=job_name,
        suite_step_failed=True,
        failed_steps=failed_steps,
        check_steps=check_steps,
        junit=JunitEvidence(case_ids, match.candidates, match.note),
    )


# meiva:note
# The artifacts one run published, as GitHub lists them. A run that published none answers an empty
# tuple, which reads as "no artifact named this job" -- the same evidence as an artifact that is
# missing, and the caller already knows how to say that.
def _run_artifacts(run_id: int, run_process: RunProcess) -> tuple[dict[str, object], ...]:
    import json

    payload = json.loads(
        _api(f"repos/{_REPO}/actions/runs/{run_id}/artifacts?per_page=100", run_process)
    )
    items = payload.get("artifacts") if is_object_dict(payload) else None
    if not is_object_list(items):
        return ()
    return tuple(item for item in items if is_object_dict(item))


# meiva:note
# The failing cases a job's JUnit artifact names. The artifact is matched by prefix against the name
# derived from the job, and the longest match wins: a job whose name does not reproduce an artifact
# name gets nothing rather than somebody else's shard, because naming a case from the wrong shard is
# worse than admitting the watch cannot name it.
def junit_case_ids(
    run_id: int,
    job_name: str,
    scratch: Path,
    run_process: RunProcess,
    *,
    attempt: int = 1,
) -> tuple[tuple[str, ...], ArtifactMatch]:
    import json

    artifacts = _run_artifacts(run_id, run_process)
    try:
        metadata = json.loads(_api(f"repos/{_REPO}/actions/runs/{run_id}", run_process))
        if not is_object_dict(metadata):
            return (), ArtifactMatch(None, "none", (), "workflow metadata is not an object")
        by_name, errors = current_publications(artifacts, attempt_started_at(metadata, attempt))
    except (ValueError, TypeError) as exc:
        return (), ArtifactMatch(None, "none", (), f"workflow attempt unverified: {exc}")
    chosen = match_artifact(job_name, tuple(by_name))
    if chosen.name is None:
        return (), replace(chosen, note="; ".join(errors)) if errors else chosen
    return _artifact_case_ids(by_name[chosen.name], scratch, run_process), chosen


# meiva:note
# The zip lands under the schedule's own run directory and is removed as soon as it is read: the
# path is chosen by the caller (`watch_round` knows the home), not invented here, because a module
# that makes up a temporary name reads the world instead of taking it as an argument.
def _artifact_case_ids(artifact_id: int, scratch: Path, run_process: RunProcess) -> tuple[str, ...]:
    scratch.mkdir(parents=True, exist_ok=True)
    bundle_path = scratch / f"artifact-{artifact_id}.zip"
    try:
        with bundle_path.open("wb") as sink:
            done = run_process(
                ["gh", "api", f"repos/{_REPO}/actions/artifacts/{artifact_id}/zip"],
                stdout=sink,
                stderr=subprocess.PIPE,
                timeout=180,
            )
        if done.returncode != 0:
            return ()
        try:
            with zipfile.ZipFile(bundle_path) as bundle:
                documents = [
                    bundle.read(entry) for entry in bundle.namelist() if entry.endswith(".xml")
                ]
        except (zipfile.BadZipFile, OSError):
            return ()
    finally:
        bundle_path.unlink(missing_ok=True)
    found: list[str] = []
    for raw in documents:
        found.extend(failing_case_ids(raw.decode("utf-8", "replace")))
    return tuple(dict.fromkeys(found))


# meiva:note
# Skip already-read attempts before listing jobs and downloading logs. The fetch
# port takes the same ledger as the round so both apply exactly the same boundary.
def fetch_runs(
    workflow: str,
    seen: Mapping[int, int],
    *,
    run_process: RunProcess,
    scratch: Path,
) -> tuple[RunFacts, ...]:
    definitions: dict[str, str] = {}
    facts: list[RunFacts] = []
    read = partial(_api, run_process=run_process)
    for item in _workflow_runs(workflow, _FETCH_PAGE, run_process):
        conclusion = item.get("conclusion")
        if not isinstance(conclusion, str) or conclusion not in {"success", "failure"}:
            continue
        run_id, attempt = item.get("id"), listing_attempt(item)
        if type(run_id) is not int or run_id <= 0:
            raise ValueError(f"{workflow} listing has no valid run ID")
        if already_read(run_id, attempt, seen):
            continue
        stamp, sha, url = item.get("created_at"), item.get("head_sha"), item.get("html_url")
        if not isinstance(stamp, str) or not isinstance(sha, str):
            raise TypeError(f"run {run_id} has no creation time or commit SHA")
        created = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        failures: tuple[Failure, ...] = ()
        job_names: tuple[str, ...] = ()
        downstream: tuple[str, ...] = ()
        green_jobs: tuple[str, ...] | None = None
        previous_failed_jobs: tuple[str, ...] | None = None
        jobs = read_attempt_jobs(_REPO, run_id, attempt, read)
        if conclusion == "success":
            green_jobs = RunFacts.green_job_names(jobs)
        if conclusion == "failure":
            failed = [job for job in jobs if job.get("conclusion") == "failure"]
            job_names = tuple(name for job in failed if isinstance(name := job.get("name"), str))
            if attempt > 1:
                previous_failed_jobs = read_previous_failed_jobs(_REPO, run_id, attempt, read)
            parsed: list[Failure] = []
            check_steps = AUDIT_CHECK_STEPS if workflow in _ALARM_WORKFLOWS else frozenset[str]()
            for job in failed:
                name = job.get("name", "")
                parsed.extend(
                    # meiva:note
                    # The coverage flag travels with the failure, not only with the run: a job that
                    # runs part of the tree reports reds no other job in the workflow can retire by
                    # passing (`_PARTIAL_JOBS`).
                    replace(
                        failure,
                        covers_full_suite=name not in _PARTIAL_JOBS,
                        kind=FAILURE_CHECK
                        if workflow in _ALARM_WORKFLOWS and failure.kind == FAILURE_TEST
                        else failure.kind,
                    )
                    for failure in _job_failures(
                        job,
                        run_id=run_id,
                        attempt=attempt,
                        check_steps=check_steps,
                        scratch=scratch,
                        run_process=run_process,
                    )
                )
            failures = tuple(parsed)
            if sha not in definitions:
                definitions[sha] = _workflow_text(workflow, sha, run_process)
            if definitions[sha]:
                downstream = downstream_failing_jobs(definitions[sha], job_names)
        facts.append(
            RunFacts(
                workflow=workflow,
                head_sha=sha,
                created_at=created,
                conclusion=conclusion,
                failures=failures,
                html_url=url if isinstance(url, str) else None,
                job_names=job_names,
                downstream_jobs=downstream,
                covers_full_suite=workflow in _FULL_SUITE_WORKFLOWS,
                run_id=run_id,
                attempt=attempt,
                previous_failed_jobs=previous_failed_jobs,
                green_jobs=green_jobs,
                head_title=_commit_subject(sha, run_process) if conclusion == "failure" else "",
            )
        )
    return tuple(facts)


# meiva:note
# One run's newest attempt, as GitHub holds it now rather than as the listing described it: an
# attempt can start or finish between the listing and the card, and the gate must answer about the
# attempt that exists when it is asked. Two reads, because the attempt number is a field of the run
# and one attempt's jobs are listed under it. The attempt number is parsed by the same helper the
# listing uses, so the two cannot drift.
def latest_attempt_jobs(
    run_id: int, run_process: RunProcess
) -> tuple[int, tuple[Mapping[str, object], ...]]:
    import json

    run = json.loads(_api(f"repos/{_REPO}/actions/runs/{run_id}", run_process))
    attempt = listing_attempt(run) if is_object_dict(run) else 1
    return attempt, read_attempt_jobs(
        _REPO, run_id, attempt, partial(_api, run_process=run_process)
    )


# meiva:note
# The merge commit's subject, so a card names the change instead of only a sha. Read for a failing
# run alone: a green run's subject is not evidence anyone acts on.
def _commit_subject(sha: str, run_process: RunProcess) -> str:
    if not sha:
        return ""
    result = run_process(
        ["gh", "api", f"repos/{_REPO}/commits/{sha}", "--jq", ".commit.message"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        return ""
    return result.stdout.strip().splitlines()[0][:120] if result.stdout.strip() else ""


# meiva:note
# The commits between the last green and the red, newest first, which is the list the card's heading
# promises. The compare answers oldest-first, so the reversal here is what makes the truncation in
# `card_body` keep the newest: the change that broke the run is the last one before the red.
def compare_commits(base: str, head: str, run_process: RunProcess) -> tuple[str, ...]:
    import json

    payload = json.loads(_api(f"repos/{_REPO}/compare/{base}...{head}", run_process))
    commits = payload.get("commits")
    if not is_object_list(commits):
        return ()
    lines: list[str] = []
    for commit in commits:
        if not is_object_dict(commit):
            continue
        sha = commit.get("sha")
        inner = commit.get("commit")
        message = inner.get("message", "") if is_object_dict(inner) else ""
        if not isinstance(sha, str) or not sha:
            continue
        subject = str(message).split("\n", 1)[0].strip()
        lines.append(f"{sha[:10]} {subject}".strip())
    return tuple(reversed(lines))


def _last_run_start(workflow: str, run_process: RunProcess) -> datetime | None:
    page = _FETCH_PAGE if workflow in _PR_RUNNING_WORKFLOWS else 1
    runs = _workflow_runs(workflow, page, run_process)
    if not runs:
        return None
    stamp = runs[0].get("created_at")
    if not isinstance(stamp, str):
        raise TypeError(f"{workflow} listing has no creation time")
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


# meiva:note
# The slot leg fails on its own. Its two reads -- the cron's own starts and whether the workflow is
# busy -- used to sit in the argument list of `slot_round`, so one bad answer took the whole round
# with it: `fire` has no catch above it, and a round that raises costs the heartbeat the supervisor
# reads. A failure here becomes one named note, and the round still reports the reds it did read.
#
# The leg is skipped, not run with `last_schedule_start=None`: that value means "this workflow
# never started here", and a card built from it would report a stopped cron on the strength of a
# failed read -- the exact shape of the false alarm this watch already had once.
def _slot_note(
    *,
    state_path: Path,
    uncertified: int | None,
    channel_latest: str | None,
    run_process: RunProcess,
    tracker: GithubIssueTracker,
) -> str | None:
    try:
        starts = read_scheduled_starts(
            _REPO, _RELEASE_GATE, branch="main", read=partial(_api, run_process=run_process)
        )
        busy = _workflow_busy(_RELEASE_GATE, run_process)
    except Exception as exc:
        return slot_round(
            state_path=state_path,
            now=datetime.now(UTC),
            facts=None,
            open_card=tracker.open_card,
            close_card=tracker.close_card,
            unreadable=f"{type(exc).__name__}: {exc}",
        )
    return slot_round(
        state_path=state_path,
        now=datetime.now(UTC),
        facts=SlotFacts(
            last_schedule_start=starts[0] if starts else None,
            busy=busy,
            uncertified_commits=uncertified,
            channel_latest=channel_latest,
            scheduled_starts=starts,
            cadence=RELEASE_GATE_SLOT_CADENCE,
        ),
        open_card=tracker.open_card,
        close_card=tracker.close_card,
    )


# meiva:note
# Queued or running workflow activity suppresses a new slot complaint. It does not prove that
# an existing scheduled-arrival gap recovered; only the scheduled-run reader can establish that.
def _workflow_busy(workflow: str, run_process: RunProcess) -> bool:
    return any(
        run.get("status") in ("queued", "in_progress")
        for run in _workflow_runs(workflow, 20, run_process)
    )


# meiva:note
# How far `channel/latest` trails `main`: the gate skips a slot when nothing is uncertified, and
# that skip suppresses a new complaint. This distance does not resolve an existing scheduled
# gap. An unreadable compare returns None, and the card then says so rather than claiming there
# is work waiting.
def _uncertified_commits(run_process: RunProcess) -> tuple[int | None, str | None]:
    import json

    try:
        payload = json.loads(
            _api(f"repos/{_REPO}/compare/channel/latest...main?per_page=1", run_process)
        )
    except RuntimeError:
        return None, None
    if not is_object_dict(payload):
        return None, None
    latest = payload.get("base_commit")
    ahead = payload.get("ahead_by")
    sha = latest.get("sha") if is_object_dict(latest) else None
    return (ahead if isinstance(ahead, int) else None), (sha if isinstance(sha, str) else None)


# meiva:note
# The notice the watch owes whoever acts on its alerts: new `main-red` GitHub Issues (with link)
# and the one-shot first-suspect notice reach the report lead, copied to the Cluster Operator, via
# agent messaging rather than retired task tracker.
def _notify_lead(text: str, report_agent: int) -> None:
    for recipient in dict.fromkeys((report_agent, _COPY_AGENT)):
        meiva.agents.send_message(recipient, text)


def watch_round(*, inputs: ScheduleInputs, home: Path, report_agent: int) -> None:
    state_path = _state_path(home)
    run_process = subprocess.run
    notify = partial(_notify_lead, report_agent=report_agent)
    tracker = GithubIssueTracker(_REPO, run_process=run_process, notify=notify)
    case_reader = JunitReader(
        _artifacts_path(),
        run_process,
        budget=partial(Deadline.after, SYSTEM_TIMERS, 120),
    )
    line = watch_once(
        state_path=state_path,
        now=datetime.now(UTC),
        fetch=partial(fetch_runs, run_process=run_process, scratch=_artifacts_path()),
        read_case=case_reader,
        review_history=case_reader.history,
        last_start=partial(_last_run_start, run_process=run_process),
        open_card=tracker.open_card,
        close_card=tracker.close_card,
        notify=notify,
        emit=lambda payload: emit_system_event(
            _EVENT_NAME,
            payload,
            process=_PROCESS_NAME,
            producer=inputs.producer,
            machine_reader=inputs.machine.name,
            image=inputs.image,
            home=inputs.home,
        ),
        workflows=(
            _RELEASE_GATE,
            _NIGHTLY,
            _CI_NIGHTLY,
            _SCHEDULED_AUDITS,
            _MODEL_PRICING,
            _BRANCH_PROTECTION,
            _RANDOM_ORDER,
            _CLOCK_SHIFT,
        ),
        compare=partial(compare_commits, run_process=run_process),
        attempt_of=partial(latest_attempt_jobs, run_process=run_process),
        blind_min_streams=settings.daemon.main_red_watch_blind_streams,
        blind_stream_rounds=settings.daemon.main_red_watch_blind_stream_rounds,
        suspect_window=timedelta(hours=settings.daemon.main_red_watch_suspect_window_hours),
        liveness=(
            LivenessStream("nightly", _NIGHTLY, NIGHTLY_STALE_AFTER),
            LivenessStream(
                "nightly-full",
                _CI_NIGHTLY,
                NIGHTLY_STALE_AFTER,
                make_up=(
                    "`gh workflow run ci.yml --ref main` (full suite, publishes nothing, about ten "
                    "to fifteen minutes)."
                ),
            ),
            LivenessStream("scheduled-audits", _SCHEDULED_AUDITS, NIGHTLY_STALE_AFTER),
            LivenessStream("model-pricing", _MODEL_PRICING, NIGHTLY_STALE_AFTER),
            LivenessStream("random-order", _RANDOM_ORDER, NIGHTLY_STALE_AFTER),
            LivenessStream("clock-shift", _CLOCK_SHIFT, NIGHTLY_STALE_AFTER),
            LivenessStream("branch-protection-audit", _BRANCH_PROTECTION, WEEKLY_STALE_AFTER),
        ),
    )
    uncertified, channel_latest = _uncertified_commits(run_process)
    slot_note = _slot_note(
        state_path=state_path,
        uncertified=uncertified,
        channel_latest=channel_latest,
        run_process=run_process,
        tracker=tracker,
    )
    if slot_note is not None:
        line = f"{line} | {slot_note}"
    print(f"[{datetime.now(UTC).isoformat()}] {line}", flush=True)


if __name__ == "__main__":
    home = resolve_meiva_home()
    with open_schedule_entry(
        globals().get("MEIVA_SCHEDULE_INPUTS"), home=home, process=_PROCESS_NAME
    ) as inputs:
        watch_round(
            inputs=inputs,
            home=home,
            report_agent=report_agent_from_environ(os.environ),
        )
