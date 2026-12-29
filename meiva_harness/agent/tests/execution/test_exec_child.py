from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from langchain_core.messages import HumanMessage

from base.host.boundary.untyped import object_of
from base.native_process.tests.host_pipe import live_host_control
from base.tests.agent_ids import agent_uuid
from meiva_harness.agent.execution.protocol import (
    describe_context,
    make_request_path,
    make_result_path,
    read_result,
    write_request,
)
from meiva_harness.agent.execution.tests.launch import exec_launch, install_harness_entrypoint
from meiva_harness.context.turn.tests.fixtures import exec_context

AGENT_ID = agent_uuid(424242)


def child_env(
    tmp_path: Path,
    request_path: Path,
    result_path: Path,
    *,
    launcher_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = (os.environ if launcher_env is None else launcher_env).copy()
    env.update(
        {
            "MEIVA_HOME": str(tmp_path / "home"),
            "MEIVA_AGENT_ID": str(AGENT_ID),
            "MEIVA_PROCESS_PROFILE": "agent",
            "MEIVA_EXEC_REQUEST_FILE": str(request_path),
            "MEIVA_EXEC_RESULT_FILE": str(result_path),
            "MEIVA_EXEC_WATCHDOG_MARGIN_S": "0.5",
        }
    )
    return env


def spawn_real_child(
    tmp_path: Path,
    code: str,
    *,
    timeout_s: float = 60.0,
    state: Mapping[str, object] | None = None,
    config_overlay: dict[str, object] | None = None,
    write_request_file: bool = True,
    launcher_env: dict[str, str] | None = None,
    context: Mapping[str, object] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    exec_dir = tmp_path / "exec"
    request_path = make_request_path(exec_dir, agent_id=AGENT_ID, request_id=UUID(int=1))
    result_path = make_result_path(exec_dir, agent_id=AGENT_ID, result_id=UUID(int=2))
    if write_request_file:
        desc = context or describe_context(exec_context(424242).require_identity())
        write_request(
            request_path,
            code=code,
            context=desc,
            timeout_s=timeout_s,
            state=state,
            launch=exec_launch(config_overlay),
        )
    with live_host_control() as stdin:
        proc = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-m", "meiva_harness.agent.execution.child"],
            stdin=stdin,
            capture_output=True,
            text=True,
            env=child_env(
                tmp_path,
                request_path,
                result_path,
                launcher_env=launcher_env,
            ),
            timeout=120,
            check=False,
        )
    return proc, request_path, result_path


def test_child_simple_code_done_envelope(tmp_path: Path) -> None:
    proc, request, result = spawn_real_child(tmp_path, "print('hello exec child')")
    assert proc.returncode == 0, proc.stderr
    assert "hello exec child" in proc.stdout
    assert request.exists()
    payload = read_result(result)
    assert payload.kind == "done"
    assert payload.code_reached is True
    assert payload.state_update is None
    assert payload.sdk_calls == []


def test_child_context_matches_the_hosts_context(tmp_path: Path) -> None:
    host = exec_context(424242, actor="schedule:3")
    code = (
        "import json\nfrom concurrent.futures import ThreadPoolExecutor\nimport meiva\n"
        "who = meiva.context.identity\n"
        "with ThreadPoolExecutor(2) as pool:\n"
        "    seen = list(pool.map(lambda _: str(meiva.context.identity.agent_id), range(3)))\n"
        "print(json.dumps([str(who.agent_id), who.owns_loop, who.actor, seen]))\n"
    )
    proc, _request, result = spawn_real_child(
        tmp_path, code, context=describe_context(host.require_identity())
    )
    assert proc.returncode == 0, proc.stderr
    assert read_result(result).kind == "done"
    seen = object_of(json.loads, proc.stdout.strip().splitlines()[-1])
    assert seen == [str(AGENT_ID), True, "schedule:3", [str(AGENT_ID)] * 3]


def test_child_sdk_call_tally_reports_real_executions(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("hello", encoding="utf-8")
    code = f"""
import meiva
meiva.files.read({str(sample)!r})
for _ in range(3):
    meiva.files.read({str(sample)!r})
if False:
    meiva.files.read('/never-executed')
print('tally done')
"""
    proc, _request, result = spawn_real_child(tmp_path, code)
    assert proc.returncode == 0, proc.stderr
    payload = read_result(result)
    assert payload.kind == "done"
    assert payload.sdk_calls == [{"method": "files.read", "count": 4}]


def test_missing_request_writes_crashed_envelope_after_healthy_boot(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(tmp_path, "pass", write_request_file=False)

    assert proc.returncode == 0, proc.stderr
    payload = read_result(result)
    assert payload.kind == "crashed"
    assert payload.exc_type == "FileNotFoundError"
    assert "child.py" in (payload.full_traceback or "")
    assert payload.code_reached is False


def test_stdlib_envelope_writer_produces_a_readable_crashed_result(tmp_path: Path) -> None:
    from meiva_harness.agent.execution.protocol import ResultPayload, write_result_stdlib

    result = tmp_path / "result.json"
    write_result_stdlib(
        result,
        ResultPayload(
            kind="crashed",
            exc_type="ValueError",
            exc_msg="fallback boom",
            full_traceback="ValueError: fallback boom",
            code_reached=False,
        ),
    )

    payload = read_result(result)
    assert payload.kind == "crashed"
    assert payload.exc_type == "ValueError"
    assert payload.exc_msg == "fallback boom"
    assert "ValueError: fallback boom" in (payload.full_traceback or "")
    assert result.stat().st_mode & 0o777 == 0o600
    assert payload.code_reached is False


def test_child_attach_registration_reaches_result_envelope(tmp_path: Path) -> None:
    install_harness_entrypoint(tmp_path / "home")
    image = tmp_path / "render.png"
    image.write_bytes(b"png")
    proc, _request, result = spawn_real_child(
        tmp_path,
        f"import meiva\nmeiva.self.attach({str(image)!r}, label='render result')",
        config_overlay={"llm_model": "claude-sonnet-5"},
        state={"messages": [HumanMessage(content="attach it")], "halted": False},
    )

    assert proc.returncode == 0, proc.stderr
    delta = read_result(result).state_update
    assert delta is not None
    assert delta["attach"] == [{"path": str(image.resolve()), "label": "render result"}]


def test_child_attach_rejected_for_text_only_model(tmp_path: Path) -> None:
    install_harness_entrypoint(tmp_path / "home")
    proc, _request, result = spawn_real_child(
        tmp_path,
        "import meiva\nmeiva.self.attach('/tmp/render.png')",
        config_overlay={"llm_model": "glm-5.3"},
        state={"messages": [HumanMessage(content="attach it")], "halted": False},
    )

    assert proc.returncode == 0, proc.stderr
    assert "meiva.self.attach is unavailable" in proc.stdout
    assert "text-only" in proc.stdout
    payload = read_result(result)
    assert payload.kind == "crashed"
    assert "text-only" in (payload.exc_msg or "")


def test_child_crash_writes_envelope_with_traceback(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(tmp_path, "raise ValueError('boom')")
    assert proc.returncode == 0
    assert "ValueError: boom" in proc.stdout
    assert "Traceback" in proc.stdout
    payload = read_result(result)
    assert payload.kind == "crashed"
    assert payload.exc_type == "ValueError"
    assert "boom" in (payload.exc_msg or "")
    assert "ValueError" in (payload.full_traceback or "")


def test_child_state_slot_and_plugin_delta_round_trip(tmp_path: Path) -> None:
    state = {
        "messages": [HumanMessage(content="hi from snapshot")],
        "halted": False,
    }
    proj = tmp_path / "proj"
    proj.mkdir()
    code = f"""
from pathlib import Path
import meiva
process_cwd = Path.cwd()
print("messages in snapshot:", len(meiva.state.messages))
print("first message:", meiva.state.messages[0].content)
meiva.cwd.set({str(proj)!r})
print("cwd after set:", meiva.cwd.get())
print("process cwd stable:", Path.cwd() == process_cwd)
"""
    proc, _request, result = spawn_real_child(tmp_path, code, state=state)
    assert proc.returncode == 0, proc.stderr
    assert "first message: hi from snapshot" in proc.stdout
    assert "cwd after set:" in proc.stdout
    assert "process cwd stable: True" in proc.stdout
    payload = read_result(result)
    assert payload.kind == "done"
    assert payload.state_update is not None
    assert payload.state_update.get("cwd") == str(proj)


def test_child_lifecycle_envelope(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(
        tmp_path,
        "from base.api_contracts.runtime.execution.lifecycle_signals import AgentRestart\nraise AgentRestart()",
    )
    assert proc.returncode == 0
    payload = read_result(result)
    assert payload.kind == "lifecycle"
    assert payload.lifecycle_type == "AgentRestart"


def test_child_watchdog_hard_exits_124(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(
        tmp_path, "import time\ntime.sleep(60)", timeout_s=0.2
    )
    assert proc.returncode == 124
    assert not result.exists()


def test_child_applies_overlay_framework(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(
        tmp_path,
        (
            "from meiva.sdk_surface.context.settings import agent_model, agent_setting\n"
            "print(agent_model())\n"
            "print(agent_setting('llm_stream_ttft_timeout_seconds'))\n"
        ),
        config_overlay={"llm_model": "deepseek-v4-pro", "llm_stream_ttft_timeout_seconds": 3.0},
    )
    assert proc.returncode == 0, proc.stderr
    payload = read_result(result)
    assert payload.kind == "done"
    assert "deepseek-v4-pro" in proc.stdout
    assert "3.0" in proc.stdout


def test_child_applies_per_agent_sdk_disable_from_the_framework_overlay(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(
        tmp_path,
        (
            "import meiva\n"
            "try:\n"
            "    meiva.web\n"
            "except AttributeError as error:\n"
            "    print('web unavailable:', type(error).__name__)\n"
            "else:\n"
            "    print('web available')\n"
        ),
        config_overlay={"sdk_disable": ["web"]},
    )

    assert proc.returncode == 0, proc.stderr
    assert read_result(result).kind == "done"
    assert "web unavailable" in proc.stdout
