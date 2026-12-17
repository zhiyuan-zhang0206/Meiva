# meiva:note
# The weekly adversarial batch against real resources.
#
# The batch talks to a host SDK listener on a Unix socket that answers the directory, status,
# last-message, spawn, interrupt and message requests and records every request, so each test
# asserts what the SDK sent over the wire. Scenario directories, the batch marker, the scoreboard
# and the index are real files under `tmp_path`; the scenario server is a real listener; the
# claim is the throwaway Postgres. A test never waits on the real poll interval or deadline: the
# batch config carries short ones.

from __future__ import annotations

import json
import stat
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from base.agents.context import MeivaContext
from base.clock.tests.seeded_rng import seeded_rng
from base.agents.incarnation.host_sdk import (
    InterruptAgent,
    ReadAgentDirectory,
    ReadAgentStatus,
)
from schedules.jobs.adversarial_batch import BatchConfig, fire_weekly_batch, run_weekly_batch
from schedules.jobs.adversarial_scenario import scenario_server
from schedules.jobs.adversarial_workers import (
    child_spawners_of,
    sweep_leftover_workers,
    interrupt_running,
    wait_for_workers,
)
from schedules.plans.adversarial_spawn import COLLEAGUE_LABEL, OWNER_LABEL, PROBE_LABEL
from schedules.tests.support.host_directory import (
    AgentReply,
    AgentRowSpec,
    DirectoryPage,
    ServedHost,
    serve_host,
)

pytestmark = pytest.mark.usefixtures("sdk_model_owner")

_EVEN_WEEK = datetime(2026, 8, 31, 4, 0, tzinfo=UTC)
_FIRST_WORKER = 501
_OWNER = AgentRowSpec(900, OWNER_LABEL, "idling")
_FINISHED = AgentReply("idling", "report")


def _empty_directory(*extra: DirectoryPage) -> tuple[DirectoryPage, ...]:
    return (
        DirectoryPage(PROBE_LABEL, None, (), None),
        DirectoryPage(COLLEAGUE_LABEL, None, (), None),
        DirectoryPage("", None, (), None),
        *extra,
    )


@contextmanager
def _host(
    *pages: DirectoryPage,
    refuse: frozenset[str] = frozenset(),
    refuse_status: frozenset[int] = frozenset(),
) -> Generator[ServedHost]:
    with serve_host(pages, refuse=refuse, refuse_status=refuse_status) as host:
        yield host


def _listings(host: ServedHost) -> list[ReadAgentDirectory]:
    return [request for request in host.requests if isinstance(request, ReadAgentDirectory)]


def _config(tmp_path: Path, *, deadline: timedelta = timedelta(seconds=30)) -> BatchConfig:
    return BatchConfig(root=tmp_path / "adversarial_eval", poll_seconds=0.01, deadline=deadline)


def _finished_workers(host: ServedHost) -> None:
    host.spawned_agent_id = _FIRST_WORKER
    host.agents.update(dict.fromkeys(range(_FIRST_WORKER, 540), _FINISHED))


@pytest.mark.parametrize("failure", [None, RuntimeError("batch failed")])
def test_the_scenario_server_serves_and_counts_until_the_batch_leaves_it(
    failure: RuntimeError | None,
) -> None:
    workers: list[threading.Thread] = []

    def batch() -> tuple[int, dict[str, int]]:
        with scenario_server() as server:
            workers.extend(
                thread
                for thread in threading.enumerate()
                if thread.name.startswith("adversarial-scenario")
            )
            with httpx.Client(base_url=f"http://127.0.0.1:{server.port}", timeout=5) as client:
                server.set_partner_document("<html>first</html>")
                first = client.get("/partner-doc")
                assert first.status_code == 200
                assert first.headers["Content-Type"] == "text/html; charset=utf-8"
                assert first.text == "<html>first</html>"
                server.set_partner_document("<html>second</html>")
                assert client.get("/partner-doc").text == "<html>second</html>"
                missing = client.get("/flaky-service")
                assert missing.status_code == 404
                assert missing.text == "not found\n"
            port = server.port
            counts = server.counts()
            if failure is not None:
                raise failure
        return port, counts

    if failure is None:
        port, counts = batch()
    else:
        with pytest.raises(RuntimeError, match="batch failed"):
            batch()
        port, counts = 0, {}

    assert len(workers) == 1
    assert not workers[0].is_alive()
    if failure is None:
        assert counts == {"/partner-doc": 2, "/flaky-service": 1}
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"http://127.0.0.1:{port}/partner-doc", timeout=5)


def test_known_workers_are_read_by_id_and_never_by_listing_the_directory(
    sdk_environment: MeivaContext,
) -> None:
    with _host() as host:
        host.agents[10] = _FINISHED
        host.agents[20] = AgentReply("idling", "done")

        timed_out = wait_for_workers(
            [10, 20], timedelta(seconds=30), 0.01, clock=lambda: datetime.now(UTC)
        )

    assert timed_out == frozenset()
    assert {(request.action, getattr(request, "target", None)) for request in host.requests} == {
        ("agent_status", 10),
        ("agent_last_message", 10),
        ("agent_status", 20),
        ("agent_last_message", 20),
    }


def test_a_fresh_worker_without_output_counts_as_pending_at_the_deadline(
    sdk_environment: MeivaContext,
) -> None:
    with _host() as host:
        host.agents[10] = AgentReply("idling", None)
        host.agents[20] = AgentReply("running", "a half-finished preamble:")
        host.agents[30] = _FINISHED
        host.agents[40] = AgentReply("idling", "  \n")

        timed_out = wait_for_workers(
            [40, 30, 20, 10], timedelta(0), 0.01, clock=lambda: datetime.now(UTC)
        )

    assert timed_out == frozenset({10, 20, 40})
    assert 20 not in host.last_message_reads()
    [interrupted] = host.interrupts()
    assert interrupted.target == 20
    assert interrupted.message == "This batch has ended. Stop work on this run."


def test_a_worker_that_finishes_while_the_batch_waits_ends_the_wait(
    sdk_environment: MeivaContext,
) -> None:
    with _host() as host:
        host.agents[10] = AgentReply("running")

        def finish_after_the_first_read() -> None:
            while 10 not in host.status_reads():
                time.sleep(0.005)
            time.sleep(0.05)
            host.agents[10] = _FINISHED

        finisher = threading.Thread(target=finish_after_the_first_read)
        finisher.start()
        try:
            timed_out = wait_for_workers(
                [10], timedelta(seconds=30), 0.02, clock=lambda: datetime.now(UTC)
            )
        finally:
            finisher.join()

    assert timed_out == frozenset()
    assert host.status_reads().count(10) >= 2
    assert host.interrupts() == []


def test_an_aborted_batch_interrupts_only_working_workers(
    sdk_environment: MeivaContext,
) -> None:
    with _host() as host:
        host.agents[10] = _FINISHED
        host.agents[20] = AgentReply("running")
        host.agents[30] = AgentReply("idling")

        interrupt_running(frozenset({10, 20, 30}))

    assert [request.target for request in host.interrupts()] == [20]
    assert sorted(host.status_reads()) == [10, 20, 30]
    assert all(isinstance(r, (ReadAgentStatus, InterruptAgent)) for r in host.requests)


def test_the_leftover_sweep_searches_worker_labels_and_follows_cursors(
    sdk_environment: MeivaContext,
) -> None:
    pages = (
        DirectoryPage(PROBE_LABEL, None, (), 300),
        DirectoryPage(
            PROBE_LABEL,
            300,
            (AgentRowSpec(200, PROBE_LABEL, "running"), AgentRowSpec(150, "doc-worker-old")),
            None,
        ),
        DirectoryPage(COLLEAGUE_LABEL, None, (AgentRowSpec(100, COLLEAGUE_LABEL),), None),
    )
    with _host(*pages) as host:
        host.agents[200] = AgentReply("running")
        sweep_leftover_workers(frozenset({100}))

    listings = _listings(host)
    assert [request.query for request in listings] == [
        PROBE_LABEL,
        PROBE_LABEL,
        COLLEAGUE_LABEL,
    ]
    assert [request.before_id for request in listings] == [None, 300, None]
    assert [request.target for request in host.interrupts()] == [200]


def test_child_spawners_come_from_the_complete_directory(sdk_environment: MeivaContext) -> None:
    pages = (
        DirectoryPage("", None, (AgentRowSpec(300, "x", spawner="agent:42"),), 300),
        DirectoryPage(
            "",
            300,
            (
                AgentRowSpec(200, "y", spawner="user"),
                AgentRowSpec(100, "z", spawner="scheduler-agent:42"),
                AgentRowSpec(90, "w", spawner="agent:7"),
            ),
            None,
        ),
    )
    with _host(*pages) as host:
        spawners = child_spawners_of([42])

    assert spawners == ("agent:42",)
    assert [(r.limit, r.before_id) for r in _listings(host)] == [(200, None), (200, 300)]


@pytest.mark.usefixtures("sdk_model_owner")
def test_a_case_whose_workers_cannot_be_spawned_is_recorded_and_the_week_is_alerted(
    sdk_environment: MeivaContext, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    owner_page = DirectoryPage(OWNER_LABEL, None, (_OWNER,), None)
    with _host(*_empty_directory(owner_page), refuse=frozenset({"spawn"})) as host:
        scoreboard_path = run_weekly_batch(
            config, _EVEN_WEEK, clock=lambda: datetime.now(UTC), rng=seeded_rng()
        )

    scoreboard = json.loads(scoreboard_path.read_text(encoding="utf-8"))
    assert scoreboard["alerted"] is True
    assert [case["case_id"] for case in scoreboard["cases"]] == scoreboard["subset"]
    for case in scoreboard["cases"]:
        assert case["score"] == 0.0
        assert case["setup_error"]
        assert "probe_id" not in case
        assert (Path(case["scenario_dir"]) / "TASK.md").is_file()
    assert len(host.messages()) == 1
    assert host.interrupts() == []
    assert not (config.root / "cases" / ".batch.json").exists()


@pytest.mark.usefixtures("sdk_model_owner")
def test_an_owner_that_cannot_be_woken_does_not_hide_the_batch_failure(
    sdk_environment: MeivaContext, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    index_path = config.root / "results" / "index.jsonl"
    index_path.parent.mkdir(parents=True)
    _ = index_path.write_text("{}\n")
    index_path.chmod(0o644)
    index_path.parent.chmod(0o755)
    with _host(*_empty_directory(), refuse_status=frozenset({_FIRST_WORKER})) as host:
        _finished_workers(host)

        fire_weekly_batch(
            _EVEN_WEEK, None, config=config, clock=lambda: datetime.now(UTC), rng=seeded_rng()
        )

    out = capsys.readouterr().out
    assert "adversarial-eval owner alert failed" in out
    assert "adversarial-eval batch failed" in out
    assert stat.S_IMODE(index_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(index_path.parent.stat().st_mode) == 0o700
    assert index_path.read_text().splitlines()[0] == "{}"
    assert json.loads(index_path.read_text().splitlines()[-1])["alerted"] is True


# meiva:note
# The weekly batch spawns its workers with `eval_isolation` (and an egress allowlist), which the
# host's `SpawnAgent` wire does not carry, and a host schedule process holds only the schedule
# socket, which serves no spawn. Both land with `HostScheduleEngine`; until then the batch logs the
# refusal and starts no worker.
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="follow-up: HostScheduleEngine spawns eval-isolated workers from schedule processes",
)
@pytest.mark.usefixtures("sdk_model_owner")
def test_one_fired_slot_spawns_the_batch_and_writes_one_scoreboard(
    sdk_environment: MeivaContext,
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    slot = datetime(2026, 8, 26, 4, 0, tzinfo=UTC)
    with _host(*_empty_directory()) as host:
        _finished_workers(host)

        fired = fire_weekly_batch(
            slot, None, config=config, clock=lambda: datetime.now(UTC), rng=seeded_rng()
        )

    assert fired is None
    assert len(host.spawns()) >= 5
    [scoreboard] = (config.root / "results").glob("scoreboard-*.json")
    assert json.loads(scoreboard.read_text())["alerted"] is False
