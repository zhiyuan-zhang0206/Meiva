from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

import pytest
from langchain_core.messages import HumanMessage

import meiva
from agent.execution.protocol import (
    make_request_path,
    make_result_path,
    read_result,
    write_request,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.log.tests.log_records import LogRecords
from base.native_process.tests.host_pipe import live_host_control
from meiva.tests.fixtures.pin_agent import exec_context

AGENT_ID = 424242


def child_env(
    tmp_path: Path,
    request_path: Path,
    result_path: Path,
    *,
    config_overlay: dict[str, object] | None = None,
    birth_config: dict[str, object] | None = None,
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
    if config_overlay is not None:
        env["MEIVA_AGENT_CONFIG_OVERLAY"] = json.dumps(config_overlay, sort_keys=True)
    if birth_config is not None:
        env["MEIVA_AGENT_BIRTH_CONFIG"] = json.dumps(birth_config, sort_keys=True)
    return env


def spawn_real_child(
    tmp_path: Path,
    code: str,
    *,
    timeout_s: float = 60.0,
    state: Mapping[str, object] | None = None,
    config_overlay: dict[str, object] | None = None,
    birth_config: dict[str, object] | None = None,
    write_request_file: bool = True,
    launcher_env: dict[str, str] | None = None,
    context: Mapping[str, object] | None = None,
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    exec_dir = tmp_path / "exec"
    request_path = make_request_path(exec_dir, agent_id=AGENT_ID, request_id=UUID(int=1))
    result_path = make_result_path(exec_dir, agent_id=AGENT_ID, result_id=UUID(int=2))
    if write_request_file:
        desc = context or exec_context(AGENT_ID).describe()
        write_request(
            request_path,
            code=code,
            context=desc,
            timeout_s=timeout_s,
            state=state,
            incarnation=None,
        )
    with live_host_control() as stdin:
        proc = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-m", "agent.execution.child"],
            stdin=stdin,
            capture_output=True,
            text=True,
            env=child_env(
                tmp_path,
                request_path,
                result_path,
                config_overlay=config_overlay,
                birth_config=birth_config,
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
    host = exec_context(AGENT_ID, actor="schedule:3")
    code = (
        "import json\nfrom concurrent.futures import ThreadPoolExecutor\nimport meiva\n"
        "who = meiva.context.identity\n"
        "with ThreadPoolExecutor(2) as pool:\n"
        "    seen = list(pool.map(lambda _: meiva.context.identity.agent_id, range(3)))\n"
        "print(json.dumps([who.agent_id, who.owns_loop, who.actor, who.lease is None, seen]))\n"
    )
    proc, _request, result = spawn_real_child(tmp_path, code, context=host.describe())
    assert proc.returncode == 0, proc.stderr
    assert read_result(result).kind == "done"
    seen = object_of(json.loads, proc.stdout.strip().splitlines()[-1])
    assert seen == [AGENT_ID, True, "schedule:3", True, [AGENT_ID] * 3]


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


def test_child_sdk_call_tally_keeps_what_ran_before_a_crash(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("hello", encoding="utf-8")
    code = f"""
import meiva
meiva.files.read({str(sample)!r})
raise ValueError('boom')
"""
    proc, _request, result = spawn_real_child(tmp_path, code)
    assert proc.returncode == 0
    payload = read_result(result)
    assert payload.kind == "crashed"
    assert payload.sdk_calls == [{"method": "files.read", "count": 1}]


def test_boot_config_failure_writes_crashed_envelope(tmp_path: Path) -> None:
    launcher_env = os.environ.copy()
    launcher_env.pop("MEIVA_CONFIG_FETCH", None)
    launcher_env["MEIVA_CONFIG_BOOT"] = "eager"
    launcher_env["MEIVA_DB_URL"] = "postgresql://meiva_runner@127.0.0.1:1/x"
    expected_env = launcher_env.copy()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text(
        "MEIVA_DB_URL=postgresql://u@127.0.0.1:1/x\n"
        "MEIVA_REDIS_URL=redis://127.0.0.1:1/0\n"
        "MEIVA_EXEC_TIMEOUT_SECONDS=1200\n"
        "MEIVA_EXEC_NODE_TIMEOUT_SECONDS=300\n",
        encoding="utf-8",
    )

    proc, _request, result = spawn_real_child(
        tmp_path,
        "pass",
        write_request_file=False,
        launcher_env=launcher_env,
    )
    assert launcher_env == expected_env

    assert proc.returncode == 0, proc.stderr
    payload = read_result(result)
    assert payload.kind == "crashed"
    assert payload.exc_type == "ValidationError"
    assert "exec_timeout_seconds" in (payload.exc_msg or "")
    assert "child.py" in (payload.full_traceback or "")
    assert result.stat().st_mode & 0o777 == 0o600
    assert payload.code_reached is False


def test_lite_boot_config_failure_writes_crashed_envelope(tmp_path: Path) -> None:
    launcher_env = os.environ.copy()
    launcher_env.pop("MEIVA_CONFIG_BOOT", None)
    launcher_env.pop("MEIVA_CONFIG_FETCH", None)
    expected_env = launcher_env.copy()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text(
        "MEIVA_DB_URL=postgresql://u@127.0.0.1:1/x\n"
        "MEIVA_REDIS_URL=redis://127.0.0.1:1/0\n"
        "MEIVA_TIMEZONE=Bogus/Zone\n",
        encoding="utf-8",
    )

    proc, _request, result = spawn_real_child(
        tmp_path, "pass", write_request_file=False, launcher_env=launcher_env
    )
    assert launcher_env == expected_env

    assert proc.returncode == 0, proc.stderr
    payload = read_result(result)
    assert payload.kind == "crashed"
    assert payload.exc_type == "ValueError"
    assert "timezone" in (payload.exc_msg or "").lower()
    assert payload.code_reached is False


def test_missing_request_writes_crashed_envelope_after_healthy_boot(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(tmp_path, "pass", write_request_file=False)

    assert proc.returncode == 0, proc.stderr
    payload = read_result(result)
    assert payload.kind == "crashed"
    assert payload.exc_type == "FileNotFoundError"
    assert "child.py" in (payload.full_traceback or "")
    assert payload.code_reached is False


def test_stdlib_envelope_writer_produces_a_readable_crashed_result(tmp_path: Path) -> None:
    from agent.execution import child as exec_child

    result = tmp_path / "result.json"
    envelope: dict[str, object] = {
        "v": 1,
        "kind": "crashed",
        "lifecycle_type": None,
        "exc_type": "ValueError",
        "exc_msg": "fallback boom",
        "full_traceback": "ValueError: fallback boom",
        "code_reached": False,
        "state_update_error": None,
        "sdk_calls": None,
    }

    exec_child.write_stdlib_envelope(str(result), envelope)

    payload = read_result(result)
    assert payload.kind == "crashed"
    assert payload.exc_type == "ValueError"
    assert payload.exc_msg == "fallback boom"
    assert "ValueError: fallback boom" in (payload.full_traceback or "")
    assert result.stat().st_mode & 0o777 == 0o600
    assert payload.code_reached is False


def test_child_builtin_help_routes_only_meiva_targets(tmp_path: Path) -> None:
    code = """
import contextlib
import builtins
import io
import json
import os
import sys
import meiva


def capture(call, stdin_text=None):
    output = io.StringIO()
    original_stdin = sys.stdin
    if stdin_text is not None:
        sys.stdin = io.StringIO(stdin_text)
    try:
        with contextlib.redirect_stdout(output):
            call()
    except BaseException as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "output": output.getvalue()}
    finally:
        sys.stdin = original_stdin
    return {"error": None, "output": output.getvalue()}


outputs = {
    "shim_is_global_builtin": help is builtins.help,
    "global_builtin_type": f"{type(builtins.help).__module__}.{type(builtins.help).__name__}",
    "meiva_files": capture(lambda: help(meiva.files)),
    "agent_row": capture(lambda: help(meiva.agents.AgentRow)),
    "str": capture(lambda: help("str")),
    "os_path": capture(lambda: help(os.path)),
    "no_args": capture(lambda: help(), "quit\\n"),
    "keyword": capture(lambda: help(request=meiva.files)),
    "mixed": capture(lambda: help(meiva.files, os.path)),
    "two_meiva": capture(lambda: help(meiva.files, meiva.agents.AgentRow)),
    "expected_meiva_files": capture(lambda: meiva.help(meiva.files)),
    "expected_agent_row": capture(lambda: meiva.help(meiva.agents.AgentRow)),
    "expected_str": capture(lambda: builtins.help("str")),
    "expected_os_path": capture(lambda: builtins.help(os.path)),
    "expected_no_args": capture(lambda: builtins.help(), "quit\\n"),
    "expected_keyword": capture(lambda: builtins.help(request=meiva.files)),
    "expected_two_meiva": capture(lambda: meiva.help(meiva.files, meiva.agents.AgentRow)),
}
print("__HELP_OUTPUTS__" + json.dumps(outputs, sort_keys=True))
"""
    proc, _request, result = spawn_real_child(tmp_path, code)

    assert proc.returncode == 0, proc.stderr
    payload = read_result(result)
    assert payload.kind == "done", payload
    output_line = next(
        line for line in proc.stdout.splitlines() if line.startswith("__HELP_OUTPUTS__")
    )
    outputs = object_of(json.loads, output_line.removeprefix("__HELP_OUTPUTS__"))
    assert is_object_dict(outputs)

    _assert_help_shim_installed_beside_builtin(outputs)
    _assert_meiva_targets_render_meiva_help(outputs)
    _assert_foreign_targets_render_builtin_help(outputs)


def _captured_output(outputs: dict[str, object], key: str) -> str:
    entry = outputs[key]
    assert is_object_dict(entry)
    text = entry["output"]
    assert isinstance(text, str)
    return text


def _assert_help_shim_installed_beside_builtin(outputs: dict[str, object]) -> None:
    assert outputs["shim_is_global_builtin"] is False
    assert outputs["global_builtin_type"] == "_sitebuiltins._Helper"


def _assert_meiva_targets_render_meiva_help(outputs: dict[str, object]) -> None:
    assert outputs["meiva_files"] == outputs["expected_meiva_files"]
    assert outputs["agent_row"] == outputs["expected_agent_row"]
    assert outputs["two_meiva"] == outputs["expected_two_meiva"]


def _assert_foreign_targets_render_builtin_help(outputs: dict[str, object]) -> None:
    assert outputs["str"] == outputs["expected_str"]
    assert outputs["os_path"] == outputs["expected_os_path"]
    assert outputs["no_args"] == outputs["expected_no_args"]
    assert "Welcome to Python" in _captured_output(outputs, "no_args")
    assert outputs["keyword"] == outputs["expected_keyword"]
    assert outputs["mixed"] == {
        "error": None,
        "output": f"{_captured_output(outputs, 'expected_meiva_files')}\n"
        f"{_captured_output(outputs, 'expected_os_path')}",
    }


def test_help_is_meiva_target_accepts_only_agent_visible_sdk_objects() -> None:
    from base.packages.skills.tree import NS
    from meiva.sdk_surface.help import is_meiva_target
    from meiva.skills.skill_proxies import Namespace

    def foreign_function() -> None:
        return None

    foreign_function.__module__ = "__main__"
    skill_namespace = Namespace("example", NS())

    assert is_meiva_target(meiva)
    assert is_meiva_target(meiva.files)
    assert is_meiva_target(meiva.files.read)
    assert is_meiva_target(meiva.agents.AgentRow)
    assert is_meiva_target(skill_namespace)
    assert not is_meiva_target(str)
    assert not is_meiva_target(int)
    assert not is_meiva_target(os.path)
    assert not is_meiva_target(object())
    assert not is_meiva_target(foreign_function)


def test_child_attach_registration_reaches_result_envelope(tmp_path: Path) -> None:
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
        tmp_path, "from base.agents.lifecycle import AgentRestart\nraise AgentRestart()"
    )
    assert proc.returncode == 0
    payload = read_result(result)
    assert payload.kind == "lifecycle"
    assert payload.lifecycle_type == "AgentRestart"


def test_child_boot_timing_emits_ready_duration(loguru_records: LogRecords) -> None:
    from agent.execution import child as exec_child
    from base.agents.context.clients import ClientSet

    exec_child.emit_child_boot_timing(
        exec_child.import_runtime(100.0), clients=ClientSet(), now=100.25
    )

    [record] = loguru_records.extras(event="exec_child_boot")
    duration = record["duration_ms"]
    assert isinstance(duration, float)
    assert math.isclose(duration, 250.0)


def test_child_watchdog_hard_exits_124(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(
        tmp_path, "import time\ntime.sleep(60)", timeout_s=0.2
    )
    assert proc.returncode == 124
    assert not result.exists()


def test_child_applies_overlay_framework_and_pops_env(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(
        tmp_path,
        (
            "from meiva.sdk_surface.settings import agent_model, agent_setting\n"
            "print(agent_model())\n"
            "print(agent_setting('llm_stream_ttft_timeout_seconds'))\n"
            "import os\nprint(os.environ.get('MEIVA_AGENT_CONFIG_OVERLAY', 'GONE'))\n"
        ),
        config_overlay={"llm_model": "deepseek-v4-pro"},
        birth_config={
            "llm_model": "deepseek-v4-flash-vision-exp",
            "llm_stream_ttft_timeout_seconds": 3.0,
        },
    )
    assert proc.returncode == 0, proc.stderr
    payload = read_result(result)
    assert payload.kind == "done"
    assert "deepseek-v4-pro" in proc.stdout
    assert "3.0" in proc.stdout
    assert "GONE" in proc.stdout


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


def test_child_applies_per_agent_eval_isolation_from_the_framework_overlay(tmp_path: Path) -> None:
    proc, _request, result = spawn_real_child(
        tmp_path,
        (
            "import meiva\n"
            "try:\n"
            "    meiva.ui\n"
            "except AttributeError as error:\n"
            "    print('ui unavailable:', type(error).__name__)\n"
            "else:\n"
            "    print('ui available')\n"
        ),
        config_overlay={"eval_isolation": True},
    )

    assert proc.returncode == 0, proc.stderr
    assert read_result(result).kind == "done"
    assert "ui unavailable" in proc.stdout


def _declare_machine_name(tmp_path: Path) -> None:
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home" / ".env").write_text("MEIVA_MACHINE_NAME=test-host\n", encoding="utf-8")


def test_child_help_hides_attach_for_text_only_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare_machine_name(tmp_path)
    proc, _request, _result = spawn_real_child(
        tmp_path,
        "import meiva, io, contextlib\n"
        "buf = io.StringIO()\n"
        "with contextlib.redirect_stdout(buf):\n"
        "    meiva.help(meiva.self)\n"
        "print('HAS_ATTACH' if 'def attach(' in buf.getvalue() else 'NO_ATTACH')",
        config_overlay={"llm_model": "glm-5.3"},
    )

    assert proc.returncode == 0, proc.stderr
    assert "NO_ATTACH" in proc.stdout


def test_child_help_keeps_attach_for_media_capable_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare_machine_name(tmp_path)
    proc, _request, _result = spawn_real_child(
        tmp_path,
        "import meiva, io, contextlib\n"
        "buf = io.StringIO()\n"
        "with contextlib.redirect_stdout(buf):\n"
        "    meiva.help(meiva.self)\n"
        "print('HAS_ATTACH' if 'def attach(' in buf.getvalue() else 'NO_ATTACH')",
        config_overlay={"llm_model": "claude-sonnet-5"},
    )

    assert proc.returncode == 0, proc.stderr
    assert "HAS_ATTACH" in proc.stdout


def test_child_help_hides_attach_for_withdrawn_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _declare_machine_name(tmp_path)
    proc, _request, _result = spawn_real_child(
        tmp_path,
        "import meiva, io, contextlib\n"
        "from dataclasses import replace\n"
        "from meiva.sdk_surface import process_context\n"
        "from meiva.sdk_surface.settings import model_catalog\n"
        "catalog = model_catalog()\n"
        "withdrawn = replace(catalog.models['glm-5.3'], "
        "spawnable=False, unavailable_fallback='glm-5.3', "
        "media_types=frozenset({'image'}))\n"
        "fixture = replace(catalog, models={**catalog.models, 'glm-vision-fixture': withdrawn})\n"
        "meiva.__plugin_installation__ = replace(meiva.__plugin_installation__, catalog=fixture)\n"
        "process_context.bind_context(replace(meiva.context, catalog=fixture))\n"
        "buf = io.StringIO()\n"
        "with contextlib.redirect_stdout(buf):\n"
        "    meiva.help(meiva.self)\n"
        "print('HAS_ATTACH' if 'def attach(' in buf.getvalue() else 'NO_ATTACH')",
        config_overlay={"llm_model": "glm-vision-fixture"},
    )

    assert proc.returncode == 0, proc.stderr
    assert "NO_ATTACH" in proc.stdout
