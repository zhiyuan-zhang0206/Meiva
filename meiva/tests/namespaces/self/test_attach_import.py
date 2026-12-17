# meiva:note
# A harness child's identity is borrowed on first use, never at import. Three probes,
# each a clean interpreter with the agent-launch environment stripped: a process with
# no handle behaves exactly as before; a process whose registration is dead keeps
# `files` / `shell` and reports the registration's own reason from every read that
# needs an identity; a process with a live registration attaches on its first
# identity read and not during `import meiva` (attaching replays the agent's state
# snapshot, which opens the database — a provider runs a fresh Python per tool call).
# meiva:link meiva/self/harness/docs/harness-attach.md


from __future__ import annotations

import base64
import json
import os
import secrets
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from meiva.self.harness.registration import HarnessRegistration, handle_digest
from meiva.self.harness.store import FileRegistrationStore

_REPO_ROOT = Path(__file__).resolve().parents[4]

_CLEAN_ENV_STRIP = frozenset(
    {
        "MEIVA_AGENT_ID",
        "MEIVA_PROCESS_PROFILE",
        "MEIVA_EXEC_REQUEST_FILE",
        "MEIVA_EXEC_RESULT_FILE",
        "MEIVA_EXEC_TIMEOUT_S",
        "MEIVA_TURN_ID",
        "MEIVA_SESSION_ID",
        "MEIVA_LOG_DIR",
        "MEIVA_AGENT_LABEL",
        "MEIVA_AGENT_DIR",
        "MEIVA_HARNESS_HANDLE",
    }
)

_PROBE = Path(__file__).with_name("attach_probes.py")


@pytest.fixture
def marker(tmp_path: Path) -> Path:
    path = tmp_path / "marker.txt"
    path.write_text("marker\n", encoding="utf-8")
    return path


# meiva:note
# The probe runs a fixed argv from this file; `sys.executable` is the test's own
# interpreter, so the subprocess call carries no shell and no caller input.
# meiva:link meiva/self/harness/docs/harness-attach.md
def _run_probe(
    marker: Path, handle: str | None = None, home: Path | None = None, ui_first: str | None = None
) -> dict[str, Any]:
    env = {key: value for key, value in os.environ.items() if key not in _CLEAN_ENV_STRIP}
    env.pop("MEIVA_HARNESS_HANDLE", None)
    if handle is not None:
        env["MEIVA_HARNESS_HANDLE"] = handle
    if home is not None:
        env["MEIVA_HOME"] = str(home)
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(_PROBE),
            str(_REPO_ROOT),
            str(marker),
            *([] if ui_first is None else [ui_first]),
        ],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    line = next(line for line in proc.stdout.splitlines() if line.startswith("REPORT "))
    return json.loads(line.removeprefix("REPORT "))


def test_a_process_without_a_handle_is_unchanged(marker: Path) -> None:
    report = _run_probe(marker)

    assert report["has_memory_at_import"] is False
    assert report["files_read"] == {"ok": "'marker'"}
    assert report["shell_run"] == {"ok": "'hi'"}
    assert report["agent_id"] == {"ok": "None"}
    assert report["context"]["error"] == "ContextOutsideProcessError"
    assert report["memory"]["error"] == "AttributeError"


def test_a_dead_session_keeps_what_needs_no_identity(marker: Path) -> None:
    report = _run_probe(marker, handle="hx_deadbeef")

    assert report["has_memory_at_import"] is False
    assert report["files_read"] == {"ok": "'marker'"}
    assert report["shell_run"] == {"ok": "'hi'"}
    for label in ("agent_id", "agent_id_again", "context", "memory"):
        assert report[label]["error"] == "HarnessAttachError", label
    # A host capability needs the host's socket, which an external harness process lacks.
    assert report["agents_send"]["error"] == "RuntimeError"
    assert "requires an active node host SDK socket" in report["agents_send"]["message"]
    assert "no harness session matches this handle" in report["agent_id"]["message"]
    assert (
        "Meiva SDK could not verify this harness session's identity"
        in report["agent_id"]["message"]
    )
    assert "read meiva.self.AGENT_ID to verify recovery" in report["agent_id"]["message"]
    assert report["agent_id"]["message"] == report["agent_id_again"]["message"]


def test_a_live_registration_attaches_on_the_first_identity_read(
    marker: Path, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text(
        (Path(os.environ["MEIVA_HOME"]) / ".env").read_text(encoding="utf-8"), encoding="utf-8"
    )
    store = FileRegistrationStore(home / "harness" / "registrations")
    handle = _handle()
    store.save(
        HarnessRegistration(
            agent_id=4242,
            harness="deepseek",
            external_session_id="sess-first-read",
            machine=os.environ.get("MEIVA_MACHINE_NAME", "probe-machine"),
            controller_pid=os.getpid(),
            handle_sha256=handle_digest(handle),
            created_at=datetime.now(UTC).isoformat(),
            expires_at=(datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
        )
    )

    report = _run_probe(marker, handle=handle, home=home)

    assert report["has_memory_at_import"] is False, "import must not replay the state snapshot"
    assert "error" not in report["agent_id"] or report["agent_id"]["error"] == "HarnessAttachError"
    assert "error" not in report["memory"] or report["memory"]["error"] == "HarnessAttachError"
    assert "no harness session matches" not in report["agent_id"].get("message", "")


# meiva:note
# A handle shaped like the one the bridge mints: 32 random bytes, URL-safe base64. The store keeps
# only its digest, so the value itself is the test's to choose.
def _handle() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()


@pytest.mark.parametrize("operation", ["ask", "close"])
def test_a_first_ui_call_without_a_host_socket_names_the_missing_host(
    marker: Path, tmp_path: Path, operation: str
) -> None:
    report = _run_probe(marker, handle="hx_no_registration", home=tmp_path, ui_first=operation)
    assert Path(report["ui_source"]).is_relative_to(_REPO_ROOT)
    assert report["ui_first"]["error"] == "RuntimeError"
    assert "requires an active node host SDK socket" in report["ui_first"]["message"]
