# meiva:note
# The launch file that carries a background session's line, and which logs the ring evicts.
from __future__ import annotations

from pathlib import Path

from meiva.shell import background_plan, log_ring


def test_the_launch_file_removes_itself_then_runs_the_line(tmp_path: Path) -> None:
    path = tmp_path / "7_build.sh"
    assert (
        background_plan.launch_file_text("echo hi", path) == f"command rm -f -- {path}\necho hi\n"
    )
    assert background_plan.source_command(path) == f". {path}"


def test_a_path_with_a_space_is_quoted_in_both_halves() -> None:
    path = Path("/work space/7_build.sh")
    assert background_plan.launch_file_text("x", path).startswith("command rm -f -- '/work space/")
    assert background_plan.source_command(path) == ". '/work space/7_build.sh'"


def _logs(*entries: tuple[str, float]) -> list[log_ring.LogFile]:
    return [log_ring.LogFile(name, modified) for name, modified in entries]


def test_logs_live_in_the_workspace_by_session_id_and_name() -> None:
    workspace = Path("/ws/4")
    assert log_ring.output_dir(workspace) == workspace / ".shell_logs"
    assert log_ring.log_path(workspace / ".shell_logs", 12, "build") == (
        workspace / ".shell_logs" / "12_build.log"
    )


def test_a_ring_within_its_size_evicts_nothing() -> None:
    logs = _logs(*((f"{i}_seed.log", float(i)) for i in range(log_ring.OUTPUT_KEEP)))
    assert log_ring.evictions(logs, live=frozenset()) == []


def test_the_oldest_logs_beyond_the_size_are_evicted_first() -> None:
    logs = _logs(*((f"{i}_seed.log", float(i)) for i in range(log_ring.OUTPUT_KEEP + 3)))
    assert log_ring.evictions(logs, live=frozenset()) == ["0_seed.log", "1_seed.log", "2_seed.log"]


def test_a_live_sessions_log_outranks_the_ring_cap() -> None:
    # meiva:note
    # A long-lived watcher's log keeps its spawn-time mtime forever (a time watcher writes nothing to stdout), so mtime-LRU alone would evict it while the session still runs.
    logs = _logs(("7_cron.log", -100.0), *((f"{100 + i}_seed.log", float(i)) for i in range(25)))
    victims = log_ring.evictions(logs, live={7})
    assert "7_cron.log" not in victims
    assert victims == [f"{100 + i}_seed.log" for i in range(5)]
    assert log_ring.evictions(logs, live=set())[0] == "7_cron.log"


def test_a_name_without_a_numeric_id_is_not_protected_by_a_live_id() -> None:
    logs = _logs(
        ("old.log", 0.0), *((f"{i}_x.log", float(i + 1)) for i in range(log_ring.OUTPUT_KEEP))
    )
    assert log_ring.evictions(logs, live={0, 1, 2}) == ["old.log"]
