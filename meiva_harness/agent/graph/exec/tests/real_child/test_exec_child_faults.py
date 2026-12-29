# meiva:note
# What the agent and the graph get back when agent code breaks the child it runs in: its streams,
# its descriptors, its exceptions, its state slot, or its process identity. Every case is one real
# child, read the way the model reads it (`plan_dispatch(...).body`).

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

import pytest

from meiva_harness.agent.execution.protocol import ResultPayload
from meiva_harness.agent.execution.tests.launch import EXEC_TEST_SETTINGS
from meiva_harness.agent.graph.exec._dispatch import plan_dispatch
from meiva_harness.agent.graph.exec._result import ExecCrashed, ExecDone, ExecResult
from meiva_harness.agent.graph.exec._subprocess import run_in_subprocess
from meiva_harness.agent.graph.exec.tests.process_inputs import real_parent
from meiva_harness.context.turn.tests.fixtures import exec_context

_EMPTY_STATE: Mapping[str, object] = {"messages": [], "halted": False}


async def _run(
    tmp_path: Path, code: str, *, state: Mapping[str, object] | None = None
) -> tuple[ExecResult, ResultPayload | None]:
    return await run_in_subprocess(
        code,
        exec_context(424242),
        asyncio.Event(),
        30.0,
        state=state,
        exec_dir=tmp_path / "exec",
        parent=real_parent(cwd=tmp_path),
        accumulation_max_chars=1_000_000,
        request_id=UUID(int=1),
        result_id=UUID(int=2),
        settings=EXEC_TEST_SETTINGS,
    )


async def test_agent_code_does_not_inherit_the_childs_future_imports(tmp_path: Path) -> None:
    result, _ = await _run(
        tmp_path,
        "from dataclasses import dataclass, fields\n"
        "@dataclass\n"
        "class Point:\n"
        "    x: int\n"
        "print(fields(Point)[0].type is int, Point(x=1))\n",
    )

    assert isinstance(result, ExecDone), result.output
    assert result.output == "True Point(x=1)\n"


# ── A failed run never reads as a finished one ──


@pytest.mark.parametrize(
    ("ending", "cause"),
    [
        ("import os, signal\nos.kill(os.getpid(), signal.SIGKILL)", "returncode=-9 [SIGKILL]"),
        ("import os\nos._exit(3)", "returncode=3"),
        (
            "import meiva\nmeiva.state_update['cwd'] = lambda: None",
            "Type is not msgpack serializable: function",
        ),
    ],
    ids=["killed", "os-exit", "unserializable-update"],
)
async def test_a_failure_after_output_is_told_to_the_agent(
    tmp_path: Path, ending: str, cause: str
) -> None:
    result, _ = await _run(tmp_path, f"print('step 1 ok')\n{ending}\n", state=_EMPTY_STATE)

    assert isinstance(result, ExecCrashed)
    body = plan_dispatch(result).body
    assert body.startswith("step 1 ok\n[exec crashed: ")
    assert cause in body


@pytest.mark.parametrize(
    "breakage",
    [
        "sys.stdout = io.StringIO()",
        "sys.stdout = object()",
        "sys.stdout.close()",
        "os.close(1)",
        "os.dup2(os.open(os.devnull, os.O_WRONLY), 1)",
        "pass",
    ],
    ids=[
        "replaced",
        "not-a-stream",
        "closed",
        "descriptor-closed",
        "descriptor-redirected",
        "intact",
    ],
)
async def test_the_traceback_reaches_the_agent_once_whatever_became_of_stdout(
    tmp_path: Path, breakage: str
) -> None:
    result, _ = await _run(
        tmp_path,
        f"import io, os, sys\nprint('step 1 ok')\n{breakage}\nraise ValueError('boom')\n",
    )

    assert isinstance(result, ExecCrashed)
    body = plan_dispatch(result).body
    assert body.startswith("step 1 ok\n")
    assert body.count('File "<agent_code>", line 4, in <module>') == 1
    assert body.count("ValueError: boom") == 1


async def test_a_traceback_follows_text_the_agents_own_stdout_still_buffers(
    tmp_path: Path,
) -> None:
    result, _ = await _run(
        tmp_path,
        "import io, sys\n"
        "sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')\n"
        "print('buffered')\n"
        "raise ValueError('boom')\n",
    )

    assert plan_dispatch(result).body.startswith("buffered\nTraceback (most recent call last):\n")


# ── An exception that resists rendering costs neither its report nor the run's state update ──


@pytest.mark.parametrize(
    ("raising", "shown"),
    [
        (
            "class Broken(Exception):\n"
            "    def __str__(self): return self.args[0]\n"
            "raise Broken({'code': 1})",
            "Broken: <exception str() failed>",
        ),
        (
            "class Broken(Exception):\n    def __str__(self): raise Broken()\nraise Broken()",
            "Broken: <exception str() failed>",
        ),
        ("raise ValueError('bad \\ud800 name')", "ValueError: bad \\ud800 name"),
        (
            "def retry(n):\n"
            "    try:\n"
            "        1 / 0\n"
            "    except ZeroDivisionError:\n"
            "        retry(n + 1)\n"
            "retry(0)",
            "RecursionError: maximum recursion depth exceeded",
        ),
        ("raise ValueError('x' * 70_000_000)", "ValueError: xxx"),
    ],
    ids=["str-returns-dict", "str-raises", "lone-surrogate", "deep-chain", "huge-message"],
)
async def test_an_exception_that_resists_rendering_is_reported_with_the_state_update(
    tmp_path: Path, raising: str, shown: str
) -> None:
    result, payload = await _run(
        tmp_path,
        f"import meiva\nmeiva.state_update['cwd'] = '/kept'\nprint('step 1 ok')\n{raising}\n",
        state=_EMPTY_STATE,
    )

    assert isinstance(result, ExecCrashed)
    body = plan_dispatch(result).body
    assert body.startswith("step 1 ok\n")
    assert shown in body
    assert 'File "<agent_code>"' in body
    assert "child.py" not in body
    assert payload is not None
    assert payload.state_update == {"cwd": "/kept"}


async def test_a_task_group_failure_shows_what_failed_inside_it(tmp_path: Path) -> None:
    result, _ = await _run(
        tmp_path,
        "import asyncio\n"
        "async def fetch():\n"
        "    raise ValueError('inner detail')\n"
        "async def main():\n"
        "    async with asyncio.TaskGroup() as group:\n"
        "        group.create_task(fetch())\n"
        "asyncio.run(main())\n",
    )

    body = plan_dispatch(result).body
    assert "ExceptionGroup: unhandled errors in a TaskGroup (1 sub-exception)" in body
    assert 'File "<agent_code>", line 3, in fetch' in body
    assert "ValueError: inner detail" in body
    assert "taskgroups.py" not in body


@pytest.mark.parametrize("separator", ["\u2028", "\x0c", "\x85", "\x1c"])
async def test_a_traceback_quotes_the_line_python_numbered(tmp_path: Path, separator: str) -> None:
    result, _ = await _run(
        tmp_path, f"text = 'a{separator}b'\nother = 1\nraise ValueError('needle')\n"
    )

    assert "line 3, in <module>\n    raise ValueError('needle')\n" in plan_dispatch(result).body


# ── A forked copy of the child is not the child ──


async def test_a_forked_copy_does_not_replace_the_result_of_the_run(tmp_path: Path) -> None:
    # meiva:note
    # The copy ends only after the original wrote its result, and a thread keeps the original
    # alive until the copy is reaped, so the copy always has the last chance to write. The copy's own
    # thread outlives its main code, as in any Python program.
    result, payload = await _run(
        tmp_path,
        "import os, sys, threading, time\n"
        "import meiva\n"
        "copy = os.fork()\n"
        "if copy == 0:\n"
        "    while not os.path.exists(os.environ['MEIVA_EXEC_RESULT_FILE']):\n"
        "        time.sleep(0.01)\n"
        "    threading.Thread(target=lambda: (time.sleep(0.2), print('copy done'))).start()\n"
        "    sys.exit(7)\n"
        "status = []\n"
        "def reap():\n"
        "    print('copy status', os.waitstatus_to_exitcode(os.waitpid(copy, 0)[1]))\n"
        "threading.Thread(target=reap).start()\n"
        "meiva.state_update['cwd'] = '/original'\n",
        state=_EMPTY_STATE,
    )

    assert isinstance(result, ExecDone), result.output
    assert result.output == "copy done\ncopy status 7\n"
    assert payload is not None
    assert payload.state_update == {"cwd": "/original"}


async def test_a_failing_forked_copy_shows_its_traceback_and_status(tmp_path: Path) -> None:
    result, _ = await _run(
        tmp_path,
        "import os\n"
        "copy = os.fork()\n"
        "if copy == 0:\n"
        "    raise ValueError('in the copy')\n"
        "print('copy status', os.waitstatus_to_exitcode(os.waitpid(copy, 0)[1]))\n",
    )

    assert isinstance(result, ExecDone), result.output
    assert "line 4, in <module>" in result.output
    assert result.output.endswith("ValueError: in the copy\ncopy status 1\n")


async def test_a_forked_worker_is_terminated_like_any_process(tmp_path: Path) -> None:
    result, _ = await _run(
        tmp_path,
        "import multiprocessing, time\n"
        "def work(ready):\n"
        "    ready.set()\n"
        "    while True:\n"
        "        try:\n"
        "            time.sleep(60)\n"
        "        except Exception:\n"
        "            pass\n"
        "context = multiprocessing.get_context('fork')\n"
        "ready = context.Event()\n"
        "worker = context.Process(target=work, args=(ready,))\n"
        "worker.start()\n"
        "ready.wait()\n"
        "worker.terminate()\n"
        "worker.join(5)\n"
        "print('exit code', worker.exitcode)\n"
        "worker.kill()\n",
    )

    assert isinstance(result, ExecDone), result.output
    assert result.output == "exit code -15\n"


# meiva:note
# macOS wakes a read blocked on a descriptor another thread closes and returns end-of-file, which
# is also how the host-death watch learns that its host is gone. Joining the watch waits for that
# wake-up; on Linux the read stays blocked and the join runs out.
async def test_closing_inherited_descriptors_is_not_the_death_of_the_host(tmp_path: Path) -> None:
    result, _ = await _run(
        tmp_path,
        "import os, threading\n"
        "watch = next(t for t in threading.enumerate() if t.name == 'parent-stdin-death-watch')\n"
        "os.closerange(3, 64)\n"
        "watch.join(1)\n"
        "print('still running')\n",
    )

    assert isinstance(result, ExecDone), plan_dispatch(result).body
    assert "still running\n" in result.output
