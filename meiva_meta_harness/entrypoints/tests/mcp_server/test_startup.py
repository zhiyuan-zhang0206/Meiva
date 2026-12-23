from __future__ import annotations

import pytest

from meiva.mcps.startup import (
    ProcessFacts,
    is_daemon_cmdline,
    socket_for_args,
    stale_daemon_pids,
)

DEFAULT = "/run/mcp_daemon.sock"


def test_two_arguments_are_no_launch() -> None:
    assert socket_for_args(["/srv/a.sock", "/srv/b.sock"], DEFAULT) is None


@pytest.mark.parametrize(
    ("cmdline", "expected"),
    [
        ([".venv/bin/python", "-m", "meiva_meta_harness.entrypoints.mcp_server"], True),
        # meiva:note
        # A `bash -lc` wrapper: the whole launch command is ONE argv element that contains the
        # module name; no element equals it, so it is never matched.
        (
            [
                "bash",
                "-lc",
                "cd /root && .venv/bin/python -m meiva_meta_harness.entrypoints.mcp_server",
            ],
            False,
        ),
    ],
)
def test_only_an_argv_shaped_python_dash_m_daemon_is_a_daemon_launch(
    cmdline: list[str], expected: bool
) -> None:
    assert is_daemon_cmdline(cmdline) is expected


DAEMON = (".venv/bin/python", "-m", "meiva_meta_harness.entrypoints.mcp_server")
ME = 100
HOME = "/home/unit"
ROOT = "/repo"


def ghosts(*processes: ProcessFacts) -> list[int]:
    return stale_daemon_pids(processes, me=ME, home=HOME, root=ROOT)


# meiva:note
# Never selected: this process itself, a daemon of another unit, a process that is no daemon, and a `bash -lc` wrapper that merely names the module.
def test_this_process_other_units_and_non_daemons_are_never_selected() -> None:
    assert (
        ghosts(
            ProcessFacts(ME, DAEMON, ROOT, HOME),
            ProcessFacts(1003, DAEMON, "/other/root", "/other/home"),
            ProcessFacts(1004, ("python", "-m", "something.else"), ROOT, HOME),
            ProcessFacts(
                1005, ("bash", "-lc", "x -m meiva_meta_harness.entrypoints.mcp_server"), ROOT, HOME
            ),
        )
        == []
    )


def test_an_unset_root_matches_no_working_directory() -> None:
    process = ProcessFacts(1006, DAEMON, "", "")
    assert stale_daemon_pids([process], me=ME, home=HOME, root="") == []
