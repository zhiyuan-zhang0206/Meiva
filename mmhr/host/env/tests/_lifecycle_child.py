"""Real child scenarios for the process-lifecycle helper tests; never imported in production.

Run as ``python _lifecycle_child.py <scenario> ...``. Each scenario writes its evidence as a
complete file published by rename so a polling test never reads a partial line.
"""

from __future__ import annotations

import json
import os
import resource
import signal
import subprocess
import sys
import time
from pathlib import Path

from base.host.boundary.untyped import object_of


def _report(path: Path, *fields: object) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(" ".join(str(field) for field in fields), encoding="utf-8")
    _ = tmp.replace(path)


def sleep() -> None:
    time.sleep(300.0)


def wait_child() -> None:
    child = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        [sys.executable, __file__, "sleep"]
    )
    _ = sys.stdout.write(f"{child.pid}\n")
    sys.stdout.flush()
    _ = child.wait()


def wait_detached_child() -> None:
    child = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        [sys.executable, __file__, "sleep"], start_new_session=True
    )
    _ = sys.stdout.write(f"{child.pid}\n")
    sys.stdout.flush()
    _ = child.wait()


def wait_stubborn_child() -> None:
    child = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        [sys.executable, __file__, "ignore_term_sleep", "ready"], stdout=subprocess.PIPE
    )
    assert child.stdout is not None
    _ = object_of(child.stdout.readline)
    _ = sys.stdout.write(f"{child.pid}\n")
    sys.stdout.flush()
    _ = child.wait()


def session() -> None:
    sys.stdout.write(f"{os.getpid()} {os.getpgrp()} {os.getsid(0)}\n")
    sys.stdout.flush()


def print_nice() -> None:
    sys.stdout.write(f"{os.getpriority(os.PRIO_PROCESS, 0)}\n")
    sys.stdout.flush()


def exit_now() -> None:
    return


def nice_tree() -> None:
    if sys.argv[2:] == ["wait"]:
        sys.stdout.write("ready\n")
        sys.stdout.flush()
        _ = sys.stdin.buffer.readline()
    child_nice = os.getpriority(os.PRIO_PROCESS, 0)
    grandchild = subprocess.check_output(  # noqa: S603 - fixed interpreter and test child script
        [sys.executable, __file__, "print_nice"],
        text=True,
    ).strip()
    sys.stdout.write(f"{child_nice} {grandchild}\n")
    sys.stdout.flush()


def _record_signal_and_exit(path: Path) -> None:
    def handler(signum: int, _frame: object) -> None:
        _report(path, signum)
        raise SystemExit(0)

    _ = signal.signal(signal.SIGTERM, handler)
    _ = signal.signal(signal.SIGINT, handler)
    Path(str(path) + ".ready").write_text("ready", encoding="utf-8")


def term_grace(path: Path) -> None:
    _record_signal_and_exit(path)
    time.sleep(300.0)


def record_signal(path: Path) -> None:
    _record_signal_and_exit(path)
    time.sleep(300.0)


def ignore_term_sleep() -> None:
    _ = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if sys.argv[2:] == ["ready"]:
        _ = sys.stdout.write("ready\n")
        sys.stdout.flush()
    time.sleep(300.0)


def ignore_term_spawn(path: Path) -> None:
    _ = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    grandchild = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        [sys.executable, __file__, "ignore_term_sleep"]
    )
    _report(path, os.getpid(), grandchild.pid)
    time.sleep(300.0)


def partial_timeout(path: Path) -> None:
    sys.stdout.write("started\n")
    sys.stdout.flush()
    grandchild = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        [sys.executable, __file__, "sleep"]
    )
    _report(path, os.getpid(), grandchild.pid)
    time.sleep(300.0)


def stdin_eof_exit() -> None:
    while sys.stdin.buffer.read(4096):
        pass


def group_siblings(path: Path) -> None:
    first = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        [sys.executable, __file__, "term_grace", str(path) + ".first"]
    )
    second = subprocess.Popen(  # noqa: S603 - fixed interpreter and test child script
        [sys.executable, __file__, "sleep"]
    )
    _report(path, os.getpid(), first.pid, second.pid)
    time.sleep(300.0)


def fd_limit(kind: str, sidecar: str | None) -> None:
    from base.host.env.lifecycle import apply_fd_limit
    from base.host.env.process_lifecycle import ProcessKind, SidecarKind

    _soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    low = 256
    if hard != resource.RLIM_INFINITY:
        low = min(low, hard)
    _ = resource.setrlimit(resource.RLIMIT_NOFILE, (low, hard))
    resolved_sidecar = None if sidecar is None else SidecarKind(sidecar)
    result = apply_fd_limit(ProcessKind(kind), sidecar=resolved_sidecar)
    soft, hard_after = resource.getrlimit(resource.RLIMIT_NOFILE)
    sys.stdout.write(json.dumps({"result": result, "soft": soft, "hard": hard_after}) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    name = sys.argv[1]
    if name == "sleep":
        sleep()
    elif name == "wait_child":
        wait_child()
    elif name == "wait_detached_child":
        wait_detached_child()
    elif name == "wait_stubborn_child":
        wait_stubborn_child()
    elif name == "session":
        session()
    elif name == "nice_tree":
        nice_tree()
    elif name == "print_nice":
        print_nice()
    elif name == "exit_now":
        exit_now()
    elif name == "term_grace":
        term_grace(Path(sys.argv[2]))
    elif name == "record_signal":
        record_signal(Path(sys.argv[2]))
    elif name == "ignore_term_sleep":
        ignore_term_sleep()
    elif name == "ignore_term_spawn":
        ignore_term_spawn(Path(sys.argv[2]))
    elif name == "partial_timeout":
        partial_timeout(Path(sys.argv[2]))
    elif name == "stdin_eof_exit":
        stdin_eof_exit()
    elif name == "group_siblings":
        group_siblings(Path(sys.argv[2]))
    elif name == "fd_limit":
        fd_limit(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    else:
        raise ValueError(f"unknown scenario: {name}")
