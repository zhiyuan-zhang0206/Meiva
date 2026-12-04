# meiva:note
# One GitHub API read for the watch jobs, with the bounded retry that the CI scripts' transport
# already owns (`scripts/ci/pull_requests/runs_api.run_gh`): a transient answer is retried a fixed
# number of times with a growing wait, and only then does the read fail.
#
# What this adds is the identification the round line needs -- how many attempts the read took.
# `gh api` answering 502 says nothing about the run: on 2026-11-08 one run's `jobs` endpoint
# answered 502 on all three machines for two hours, and an empty answer would have read as "no
# failed jobs" (task #8677). The read is a GET: an unreadable one raises, and the caller names the
# stream it belonged to.
# meiva:link schedules/README.md

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

from base.clock import Timers
from base.host.boundary.json_values import is_object_dict, is_object_list
from scripts.ci.pull_requests import runs_api
from scripts.ci.pull_requests.gh_process import GhProcess

__all__ = ["read_api", "read_attempt_jobs", "read_previous_failed_jobs"]


def read_api(path: str, *, run_process: GhProcess, timers: Timers) -> str:
    # meiva:note
    # The attempt count comes from the transport's own accounting, read after the fact: `retries`
    # counts the waits it took between attempts, so a read that gave up spent one more attempt than
    # it slept -- and `api_requests` alone would undercount a read that timed out, which the
    # transport counts as retryable but not as a request.
    stats = runs_api.FetchStats()
    try:
        return runs_api.run_gh([path], stats, run_process=run_process, timers=timers)
    except runs_api.CiRunsError as exc:
        attempts = stats.retries + 1
        raise RuntimeError(f"{exc} (unreadable after {attempts} attempt(s))") from exc


def read_attempt_jobs(
    repo: str, run_id: int, attempt: int, read: Callable[[str], str]
) -> tuple[Mapping[str, object], ...]:
    payload: object = json.loads(
        read(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    )
    jobs = payload.get("jobs") if is_object_dict(payload) else None
    if not is_object_list(jobs):
        raise ValueError(f"run {run_id} attempt {attempt} has no jobs array")
    return tuple(job for job in jobs if is_object_dict(job))


def read_previous_failed_jobs(
    repo: str, run_id: int, attempt: int, read: Callable[[str], str]
) -> tuple[str, ...] | None:
    try:
        jobs = read_attempt_jobs(repo, run_id, attempt - 1, read)
    except (RuntimeError, ValueError):
        return None
    return tuple(
        name
        for job in jobs
        if job.get("conclusion") == "failure" and isinstance(name := job.get("name"), str)
    )
