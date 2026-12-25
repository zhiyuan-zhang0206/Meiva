# meiva:note
# The shell of an external harness: a fresh interpreter that holds the Host SDK socket and binds no
# context. Its help leaves out the two members that act on a context window the Meiva Harness
# owns, and calling them is refused. A bare interpreter without the socket keeps the full help.
# It reads the skills of the home its environment names; which harness started it is not known, so
# their paths are written in full, the form every harness's file tool takes.
# meiva:link meiva/self/README.md

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import meiva
from meiva.support.packages.skills import builtin_skills, converge_skills

_REPO_ROOT = Path(meiva.__file__).resolve().parents[1]
_PROBE = Path(__file__).with_name("external_shell_probe.py")


def _run(home: Path, shown: str, **facts: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEIVA_")}
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-B", "-X", "utf8", str(_PROBE), str(_REPO_ROOT), shown],
        env={**env, "MEIVA_HOME": str(home), **facts},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    return proc.stdout


def test_an_external_harness_shell_has_neither_attach_nor_compact(tmp_path: Path) -> None:
    printed = _run(tmp_path, "self", MEIVA_HOST_SDK_SOCKET=str(tmp_path / "host.sock"))

    assert "def restart(" in printed
    assert "def attach(" not in printed
    assert "def compact(" not in printed
    refusals = [line for line in printed.splitlines() if line.startswith("REFUSED")]
    assert len(refusals) == 2
    assert all("only supported on the Meiva Harness" in line for line in refusals)


def test_an_external_harness_shell_shows_the_skills_of_its_home(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    _ = converge_skills(skills, builtin_skills(_REPO_ROOT))
    socket = str(tmp_path / "host.sock")

    index = _run(tmp_path, "skills", MEIVA_HOST_SDK_SOCKET=socket)
    root = _run(tmp_path, "skills.meiva_workflow", MEIVA_HOST_SDK_SOCKET=socket)

    assert f"Path: {skills}/meiva-goal/SKILL.md" in index
    assert f"Path: {skills}/meiva-workflow/SKILL.md" in root
    assert f"Path: {skills}/meiva-workflow/plan/SKILL.md" in root


def test_an_external_harness_shell_shows_workspace_skills_from_live_host_identity(
    tmp_path: Path,
) -> None:
    skills = tmp_path / "skills"
    _ = converge_skills(skills, builtin_skills(_REPO_ROOT))
    workspace = tmp_path / "ws"
    ws_skill = workspace / "skills" / "private-note"
    ws_skill.mkdir(parents=True)
    _ = (ws_skill / "SKILL.md").write_text(
        "---\nname: private-note\ndescription: Agent private skill\n---\n\n# Private\n",
        encoding="utf-8",
    )
    agent_id = "01967d00-0000-7000-8000-000000000001"
    reply = (
        json.dumps({"result": "identity", "agent": agent_id, "workspace": str(workspace)}) + "\n"
    ).encode()
    ready = threading.Event()
    stop = threading.Event()

    with tempfile.TemporaryDirectory(prefix="mv-ext-", dir="/tmp") as sock_dir:
        sock_path = Path(sock_dir) / "h.sock"

        def serve() -> None:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
                server.bind(str(sock_path))
                server.listen(4)
                ready.set()
                while not stop.is_set():
                    conn, _ = server.accept()
                    with conn:
                        if stop.is_set():
                            break
                        _ = conn.recv(4096)
                        conn.sendall(reply)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        assert ready.wait(timeout=5)
        try:
            index = _run(tmp_path, "skills", MEIVA_HOST_SDK_SOCKET=str(sock_path))
        finally:
            stop.set()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake:
                wake.connect(str(sock_path))
            thread.join(timeout=5)

    assert f"Path: {ws_skill}/SKILL.md" in index
    assert f"Path: {skills}/meiva-goal/SKILL.md" in index
