from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest

from meiva.support.sessions.pty import client
from meiva.support.sessions.pty.tests.job_wait import wait_for_foreground, wait_for_job
from meiva_meta_harness.pty_sessions.tests.client import pty_shells as support
from meiva_meta_harness.pty_sessions.tests.client.pty_shells import (
    new,
    output_until,
    press,
    screen,
    shell_process,
    type_line,
    wait_for,
)
from meiva_meta_harness.pty_sessions.tests.pty_service import PtyServiceProcess, service_socket
from meiva_meta_harness.pty_sessions.tests.pty_service import pty_service as pty_service

pytestmark = [
    pytest.mark.usefixtures("pty_service"),
]


def test_new_send_capture_loop(unit_home: Path) -> None:
    assert new(unit_home, "meiva-test-loop-1", unit_home) is True
    assert client.has_session("meiva-test-loop-1", socket_path=service_socket(unit_home))
    type_line(unit_home, "meiva-test-loop-1", "echo hello-pty")
    assert "hello-pty" in output_until(unit_home, "meiva-test-loop-1", "hello-pty")


def test_new_is_idempotent_for_a_live_session(unit_home: Path) -> None:
    name = "meiva-test-ido-1"
    assert new(unit_home, name, unit_home) is True
    (first,) = client.list_sessions(socket_path=service_socket(unit_home))
    assert new(unit_home, name, unit_home) is False, "a second new accepts the live session"
    (second,) = client.list_sessions(socket_path=service_socket(unit_home))
    assert second == first, "idempotent new must not relaunch"
    type_line(unit_home, name, "echo still-one-shell")
    output_until(unit_home, name, "still-one-shell")


def test_the_initial_command_runs_once_the_shell_is_ready(unit_home: Path) -> None:
    new(unit_home, "meiva-test-cmd-1", unit_home, cmd="echo initial-command-ran")
    output_until(unit_home, "meiva-test-cmd-1", "initial-command-ran")


def test_new_honors_cwd(unit_home: Path) -> None:
    cwd = unit_home / "somewhere"
    cwd.mkdir()
    new(unit_home, "meiva-test-cwd-1", cwd)
    type_line(unit_home, "meiva-test-cwd-1", "pwd")

    assert wait_for(lambda: str(cwd) in screen(unit_home, "meiva-test-cwd-1").replace("\n", ""))


def test_list_filters_by_prefix_and_has_reflects_liveness(unit_home: Path) -> None:
    for name in ("meiva-test-a-1", "meiva-test-a-2", "meiva-test-b-1"):
        new(unit_home, name, unit_home)
    assert [
        s.name for s in client.list_sessions("meiva-test-a-", socket_path=service_socket(unit_home))
    ] == [
        "meiva-test-a-1",
        "meiva-test-a-2",
    ]
    assert [s.name for s in client.list_sessions(socket_path=service_socket(unit_home))] == [
        "meiva-test-a-1",
        "meiva-test-a-2",
        "meiva-test-b-1",
    ]
    assert client.has_session("meiva-test-b-1", socket_path=service_socket(unit_home))
    assert not client.has_session("meiva-test-c-1", socket_path=service_socket(unit_home))


def test_send_transports_tricky_text(unit_home: Path) -> None:
    name = "meiva-test-b64-1"
    new(unit_home, name, unit_home)
    wide = chr(0x4F60) + chr(0x597D)
    tricky = f'quote " and spaces {wide}'
    type_line(unit_home, name, f"echo '{tricky}'")
    assert tricky in output_until(unit_home, name, tricky)


def test_send_without_enter_does_not_submit(unit_home: Path) -> None:
    name = "meiva-test-noent-1"
    new(unit_home, name, unit_home)
    type_line(unit_home, name, "echo ready-check")
    output_until(unit_home, name, "ready-check")
    client.send(name, b"echo not-submitted-yet", socket_path=service_socket(unit_home))

    assert wait_for(lambda: "echonot-submitted-yet" in "".join(screen(unit_home, name).split()))
    assert "not-submitted-yet" not in [line.strip() for line in screen(unit_home, name).split("\n")]
    press(unit_home, name, "Enter")
    output_until(unit_home, name, "not-submitted-yet")


def test_send_keys_ctrl_c_interrupts_the_foreground(unit_home: Path) -> None:
    name = "meiva-test-cc-1"
    new(unit_home, name, unit_home)
    type_line(unit_home, name, "cat")
    shell = shell_process(unit_home, name)
    job = wait_for_job(shell, ["cat"])
    wait_for_foreground(job)
    press(unit_home, name, "C-c")
    wait_for_foreground(shell)
    type_line(unit_home, name, "echo after-interrupt")
    output_until(unit_home, name, "after-interrupt")
    assert client.has_session(name, socket_path=service_socket(unit_home))


def test_send_keys_up_arrow_recalls_history(unit_home: Path) -> None:
    name = "meiva-test-up-1"
    new(unit_home, name, unit_home)
    type_line(unit_home, name, "echo arrow-marker-77")
    output_until(unit_home, name, "arrow-marker-77")
    press(unit_home, name, "Up", "Enter")
    assert wait_for(lambda: screen(unit_home, name).count("arrow-marker-77") >= 3)


def test_resize_is_seen_by_stty(unit_home: Path) -> None:
    name = "meiva-test-resize-1"
    new(unit_home, name, unit_home)
    type_line(unit_home, name, "echo stty-ready")
    output_until(unit_home, name, "stty-ready")
    client.resize(name, 100, 25, socket_path=service_socket(unit_home))
    type_line(unit_home, name, "stty size")
    output_until(unit_home, name, "25 100")


def test_capture_visible_screen_renders_tui_layout(unit_home: Path) -> None:
    name = "meiva-test-tui-1"
    new(unit_home, name, unit_home)
    type_line(unit_home, name, "echo tui-ready")
    output_until(unit_home, name, "tui-ready")
    type_line(unit_home, name, "seq 1 45")
    output_until(unit_home, name, "45")
    type_line(
        unit_home,
        name,
        "python3 -c 'import sys; sys.stdout.write(\"\\x1b[2J\\x1b[HFAKE-TOP"
        "\\x1b[5;3Hmid-cell\\x1b[8;1Hbottom-row\")'",
    )
    assert wait_for(
        lambda: screen(unit_home, name, scrollback=False).split("\n")[0].startswith("FAKE-TOP")
    )
    rows = screen(unit_home, name, scrollback=False).split("\n")
    assert rows[4].startswith("  mid-cell"), rows[:6]
    assert rows[7].startswith("bottom-row"), rows
    assert "\x1b" not in "\n".join(rows), "no raw escape sequences may leak"
    full = screen(unit_home, name)
    assert "FAKE-TOP" in full and "45" in full, "history must survive the TUI"


def test_capture_lines_caps_the_render(unit_home: Path) -> None:
    name = "meiva-test-lines-1"
    new(unit_home, name, unit_home)
    type_line(unit_home, name, "echo bulk-line-0")
    output_until(unit_home, name, "bulk-line-0")
    type_line(unit_home, name, "seq 1 45")
    output_until(unit_home, name, "45")
    tail = client.capture(name, 5, scrollback=True, socket_path=service_socket(unit_home))
    assert len(tail.splitlines()) <= 5
    assert "45" in tail and "bulk-line-0" not in tail
    assert "bulk-line-0" in client.capture(
        name, 200, scrollback=True, socket_path=service_socket(unit_home)
    )


def test_capture_rejects_a_window_outside_the_protective_bounds(unit_home: Path) -> None:
    new(unit_home, "meiva-test-bounds-1", unit_home)
    with pytest.raises(ValueError, match="out of range"):
        client.capture(
            "meiva-test-bounds-1", 0, scrollback=True, socket_path=service_socket(unit_home)
        )
    with pytest.raises(client.ServiceError) as refused:
        client.request(
            "capture",
            name="meiva-test-bounds-1",
            lines=10**9,
            socket_path=service_socket(unit_home),
        )
    assert refused.value.code == 2


def test_the_caller_env_reaches_the_shell(unit_home: Path) -> None:
    name = "meiva-test-env-1"
    new(unit_home, name, unit_home, env={"MEIVA_AGENT_ID": "01900000-0000-7000-8000-000000000042"})
    type_line(unit_home, name, "echo agent=$MEIVA_AGENT_ID")
    output_until(unit_home, name, "agent=01900000-0000-7000-8000-000000000042")


def test_the_service_profile_marker_and_virtualenv_do_not_leak_into_a_shell(
    pty_service: PtyServiceProcess, unit_home: Path
) -> None:
    pty_service.stop()
    marked = PtyServiceProcess(
        unit_home,
        {
            "MEIVA_PROCESS_PROFILE": "runner",
            "VIRTUAL_ENV": "/not/a/venv",
            "PTY_BASE_MARKER": "from-the-service-env",
        },
    )
    marked.start()
    try:
        name = "meiva-test-profile-1"
        new(unit_home, name, unit_home)
        type_line(
            unit_home,
            name,
            "env | grep -E '^(MEIVA_PROCESS_PROFILE|VIRTUAL_ENV)=' ; echo ENVCHECK_DONE",
        )
        out = output_until(unit_home, name, "ENVCHECK_DONE")
        assert "MEIVA_PROCESS_PROFILE=" not in out, out
        assert "VIRTUAL_ENV=" not in out, out
        type_line(unit_home, name, "echo base=${PTY_BASE_MARKER-unset}")
        output_until(unit_home, name, "base=unset")
        overlaid = "meiva-test-profile-2"
        new(unit_home, overlaid, unit_home, env={"VIRTUAL_ENV": "/explicit/venv"})
        type_line(unit_home, overlaid, "echo venv=$VIRTUAL_ENV")
        output_until(unit_home, overlaid, "venv=/explicit/venv")
    finally:
        client.close_all(grace_s=0.5, kill_s=2.0, socket_path=service_socket(unit_home))
        marked.stop()


def test_a_shell_inherits_no_descriptor_of_the_service(unit_home: Path) -> None:
    for name in ("meiva-test-fd-1", "meiva-test-fd-2", "meiva-test-fd-3"):
        new(unit_home, name, unit_home)
    type_line(
        unit_home,
        "meiva-test-fd-3",
        'python3 -c \'import os; print("fds", sorted(os.listdir("/dev/fd")))\'',
    )
    out = output_until(unit_home, "meiva-test-fd-3", "fds ['0', '1', '2', '3']")
    assert "fds ['0', '1', '2', '3']" in out


def test_a_session_ends_with_its_shell(unit_home: Path) -> None:
    name = "meiva-test-exit-1"
    new(unit_home, name, unit_home)
    type_line(unit_home, name, "exit")
    assert wait_for(lambda: not client.has_session(name, socket_path=service_socket(unit_home))), (
        "session must die with its shell"
    )
    assert name not in [s.name for s in client.list_sessions(socket_path=service_socket(unit_home))]
    assert not (unit_home / "run" / "pty").exists(), "no per-session record directory"


def test_ops_after_death_report_no_such_session(unit_home: Path) -> None:
    name = "meiva-test-dead-1"
    new(unit_home, name, unit_home)
    type_line(unit_home, name, "exit")
    assert wait_for(lambda: not client.has_session(name, socket_path=service_socket(unit_home)))
    for call in (
        lambda: client.send(name, b"x", socket_path=service_socket(unit_home)),
        lambda: client.capture(name, 10, scrollback=True, socket_path=service_socket(unit_home)),
        lambda: client.resize(name, 80, 24, socket_path=service_socket(unit_home)),
    ):
        with pytest.raises(client.ServiceError) as refused:
            call()
        assert refused.value.code == 3


def test_kill_reaps_the_process_tree_without_orphans(unit_home: Path) -> None:
    name = "meiva-test-killtree-1"
    new(unit_home, name, unit_home)
    shell = shell_process(unit_home, name)
    type_line(unit_home, name, "sleep 300")
    sleeper = wait_for_job(shell, ["sleep", "300"])
    verdict = client.kill(name, graceful=False, socket_path=service_socket(unit_home))
    assert verdict.interrupted is True
    assert wait_for(lambda: support.gone(shell)), "shell survived the kill"
    assert wait_for(lambda: support.gone(sleeper)), "sleep orphaned by the kill"
    assert not client.has_session(name, socket_path=service_socket(unit_home))


def test_kill_graceful_then_force(unit_home: Path) -> None:
    name = "meiva-test-killg-1"
    new(unit_home, name, unit_home)
    verdict = client.kill(name, graceful=True, socket_path=service_socket(unit_home))
    assert verdict.mode in ("graceful", "forced")
    assert wait_for(lambda: not client.has_session(name, socket_path=service_socket(unit_home)))


def test_kill_is_an_idempotent_noop_on_an_absent_session(unit_home: Path) -> None:
    verdict = client.kill(
        "meiva-test-absent-1", graceful=False, socket_path=service_socket(unit_home)
    )
    assert verdict == client.KillVerdict("noop", False)


def test_kill_then_an_immediate_same_name_new_is_a_real_session(unit_home: Path) -> None:
    name = "meiva-test-rebirth-1"
    new(unit_home, name, unit_home)
    (first,) = client.list_sessions(socket_path=service_socket(unit_home))
    client.kill(name, graceful=False, socket_path=service_socket(unit_home))
    assert new(unit_home, name, unit_home) is True
    (second,) = client.list_sessions(socket_path=service_socket(unit_home))
    assert second.pid != first.pid, "must be a fresh shell, not the dying one"
    type_line(unit_home, name, "echo reborn-ok")
    output_until(unit_home, name, "reborn-ok")


@pytest.mark.parametrize(("job", "interrupted"), [("sleep 300", True), ("sleep 300 &", False)])
def test_kill_verdict_reports_foreground_work(unit_home: Path, job: str, interrupted: bool) -> None:
    name = "meiva-test-verdict-job-1"
    new(unit_home, name, unit_home)
    type_line(unit_home, name, "echo verdict-job-ready")
    output_until(unit_home, name, "verdict-job-ready")
    type_line(unit_home, name, job)
    process = wait_for_job(shell_process(unit_home, name), ["sleep", "300"])
    if interrupted:
        wait_for_foreground(process)
    else:
        assert wait_for(lambda: screen(unit_home, name).rstrip().endswith(("$", "#")))
    assert (
        client.kill(name, graceful=False, socket_path=service_socket(unit_home)).interrupted
        is interrupted
    )
    assert not client.has_session(name, socket_path=service_socket(unit_home))


def test_a_zombie_shell_is_not_a_live_session(unit_home: Path) -> None:
    name = "meiva-test-zombie-1"
    new(unit_home, name, unit_home)
    shell = shell_process(unit_home, name)
    os.kill(shell.pid, signal.SIGSTOP)
    os.kill(shell.pid, signal.SIGKILL)
    assert wait_for(lambda: not client.has_session(name, socket_path=service_socket(unit_home)))
    assert name not in [s.name for s in client.list_sessions(socket_path=service_socket(unit_home))]


def test_initial_command_provenance_is_opt_in_and_keeps_original_allocation(
    unit_home: Path,
) -> None:
    name = "meiva-test-command-provenance"
    cmd = "echo first-allocation"
    assert new(unit_home, name, unit_home, cmd=cmd)
    default = client.request("list", prefix=name, socket_path=service_socket(unit_home))["sessions"]
    assert isinstance(default, list)
    assert "initial_command" not in default[0]
    assert (
        client.list_sessions(name, socket_path=service_socket(unit_home))[0].initial_command is None
    )
    first = client.list_sessions(
        name, include_initial_command=True, socket_path=service_socket(unit_home)
    )[0]
    assert first.initial_command == cmd
    assert not new(unit_home, name, unit_home, cmd="echo replacement")
    second = client.list_sessions(
        name, include_initial_command=True, socket_path=service_socket(unit_home)
    )[0]
    assert second.initial_command == cmd
    assert second.started_at == first.started_at


def test_list_rejects_invalid_initial_command_metadata_flag(unit_home: Path) -> None:
    with pytest.raises(client.ServiceError, match="include_initial_command must be a boolean"):
        client.request("list", include_initial_command="yes", socket_path=service_socket(unit_home))
