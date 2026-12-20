# meiva:note
# Unit tests for hermetic database transactions linter.

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from meizel.api import framework_dirs, roles_at

from scripts.lint.diagnostics import hermetic_transactions as _lint

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FRAMEWORK_DIRS = framework_dirs(roles_at(_REPO_ROOT))


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    for rel in (*_FRAMEWORK_DIRS, "scripts", "packaging"):
        (tmp_path / rel).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("snippet", "expected_phrase"),
    [
        (
            """
            import httpx

            with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                httpx.get("https://example.com")
            """,
            "Network/HTTP call (httpx.get)",
        ),
        (
            """
            from httpx import post

            with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                post("https://example.com/api", json={})
            """,
            "Network/HTTP call (httpx.post)",
        ),
        (
            """
            import requests

            with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                requests.post("https://example.com")
            """,
            "Network/HTTP call (requests.post)",
        ),
        (
            """
            import aiohttp

            async def f():
                with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                    session = aiohttp.ClientSession()
            """,
            "Network/HTTP call (aiohttp.ClientSession)",
        ),
        (
            """
            with self._state.registry.write():
                urllib.request.urlopen("https://example.com")
            """,
            "Network/HTTP call (urllib.request.urlopen)",
        ),
        (
            """
            from urllib.request import urlopen

            with self._state.registry.write():
                urlopen("https://example.com")
            """,
            "Network/HTTP call (urllib.request.urlopen)",
        ),
        (
            """
            with self._state.registry.write():
                socket.create_connection(("1.1.1.1", 80))
            """,
            "Network/HTTP call (socket.create_connection)",
        ),
        (
            """
            with self._state.registry.write():
                http_client.get("/health")
            """,
            "HTTP client call (http_client.get)",
        ),
        (
            """
            import time

            with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                time.sleep(1)
            """,
            "Sleep call (time.sleep)",
        ),
        (
            """
            import asyncio

            async def f():
                with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                    await asyncio.sleep(0.5)
            """,
            "Sleep call (asyncio.sleep)",
        ),
        (
            """
            from time import sleep

            with self._state.registry.write():
                sleep(2)
            """,
            "Sleep call (time.sleep)",
        ),
        (
            """
            import subprocess

            with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                subprocess.run(["echo", "hello"])
            """,
            "Subprocess call (subprocess.run)",
        ),
        (
            """
            from subprocess import Popen

            with self._state.registry.write():
                proc = Popen(["ls"])
            """,
            "Subprocess call (subprocess.Popen)",
        ),
        (
            """
            import asyncio

            async def f():
                with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                    proc = await asyncio.create_subprocess_exec("git", "status")
            """,
            "Subprocess call (asyncio.create_subprocess_exec)",
        ),
        (
            """
            with self._state.registry.write():
                os.system("rm -rf /tmp/foo")
            """,
            "Subprocess call (os.system)",
        ),
        (
            """

            async def f():
                with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                    result = await llm.ainvoke([prompt])
            """,
            "LLM / Runnable async invocation (llm.ainvoke)",
        ),
        (
            """

            with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                result = model.invoke([prompt])
            """,
            "LLM invocation (model.invoke)",
        ),
        (
            """
            with self._state.registry.write():
                result = chain.invoke({"input": "query"})
            """,
            "LLM invocation (chain.invoke)",
        ),
        (
            """
            with self._state.registry.write():
                client.chat.completions.create(model="gpt-4", messages=[])
            """,
            "LLM client create call (client.chat.completions.create)",
        ),
        (
            """
            with self._state.registry.write():
                client.messages.create(model="claude-3-opus", messages=[])
            """,
            "LLM client create call (client.messages.create)",
        ),
        (
            """
            import openai

            with self._state.registry.write():
                openai.chat.completions.create(model="gpt-4o", messages=[])
            """,
            "LLM library client call (openai.chat.completions.create)",
        ),
        (
            """
            from anthropic import Anthropic

            with self._state.registry.write():
                client = Anthropic()
            """,
            "LLM library client call (anthropic.Anthropic)",
        ),
    ],
)
def test_violations_detected(snippet: str, expected_phrase: str) -> None:
    errors = _lint.scan_source(textwrap.dedent(snippet))
    assert len(errors) == 1
    assert expected_phrase in errors[0][1]


@pytest.mark.parametrize(
    "snippet",
    [
        """
        import requests

        res = requests.get("https://example.com")
        with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
            conn.execute("INSERT INTO responses VALUES (?)", (res.text,))
        """,
        """
        with self._state.registry.write():
            conn.execute("UPDATE agents_meta SET status = 'active'")
            cur = conn.cursor()
            rows = cur.fetchall()
            conn.commit()
        """,
        """
        from langchain_core.messages import SystemMessage, HumanMessage

        async def f():
            with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                msg = SystemMessage(content="system instructions")
                hmsg = HumanMessage(content="user query")
                dump = msg.model_dump()
        """,
        """
        with self._state.registry.write():
            data = {"key": 1, "items": [1, 2, 3]}
            length = len(data["items"])
            text = str(length)
        """,
        """
        import time

        with self._state.registry.write():
            time.sleep(0.01)  # hermetic-tx-ok: deliberate lock contention test
        """,
        """
        import requests

        with self._state.registry.write():
            requests.get("https://localhost:8000")  # tx-external-io-ok: bootstrap loopback probe
        """,
    ],
)
def test_allowed_cases_clean(snippet: str) -> None:
    errors = _lint.scan_source(textwrap.dedent(snippet))
    assert errors == []


def test_main_clean_on_clean_target(fake_repo: Path) -> None:
    clean_file = _write(
        fake_repo,
        "base/clean.py",
        """
        with self._state.registry.write():
            conn.execute("SELECT 1")
        """,
    )
    assert _lint.main([str(clean_file)], repo_root=fake_repo) == 0


def test_main_fails_on_violation(fake_repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad_file = _write(
        fake_repo,
        "base/bad.py",
        """
        import time

        with self._state.registry.write():
            time.sleep(1)
        """,
    )
    ret = _lint.main([str(bad_file)], repo_root=fake_repo)
    assert ret == 1
    captured = capsys.readouterr()
    assert "base/bad.py:5: Sleep call (time.sleep)" in captured.out
    assert "SQLite holds the writer lock" in captured.err


def test_main_skips_test_files_by_default(fake_repo: Path) -> None:
    _write(
        fake_repo,
        "meiva_meta_harness/tests/base/test_contention.py",
        """
        import time

        with self._state.registry.write():
            time.sleep(0.1)
        """,
    )
    assert _lint.main([], repo_root=fake_repo) == 0


def test_main_rejects_missing_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert _lint.main(["nonexistent_path_xyz.py"]) == 1
    assert "error: target path(s) not found" in capsys.readouterr().err


@pytest.mark.parametrize(
    "context",
    [
        "HOST_DB.write(database, darwin=darwin, timeout_s=timeout)",
        "self._state.registry.write()",
        "_write_transaction(database, darwin=darwin, timeout_s=timeout)",
        "self._access.write()",
        "writes.local_turn_transaction(agent, write=True)",
    ],
)
def test_sqlite_write_shapes_reject_sleep(context: str) -> None:
    errors = _lint.scan_source(f"with {context}:\n    time.sleep(1)\n")
    assert len(errors) == 1
    assert errors[0][0] == 2


@pytest.mark.parametrize(
    "context",
    [
        "HOST_DB.read(database, timeout_s=timeout)",
        "writes.local_turn_transaction(agent, write=False)",
        "output.write()",
        "conn.transaction()",
    ],
)
def test_other_contexts_do_not_hold_the_sqlite_write_lock(context: str) -> None:
    assert _lint.scan_source(f"with {context}:\n    time.sleep(1)\n") == []


def test_following_context_opens_under_write_lock() -> None:
    errors = _lint.scan_source(
        "with HOST_DB.write(database, darwin=False, timeout_s=1), requests.get(url):\n    pass\n"
    )
    assert len(errors) == 1
    assert errors[0][0] == 1
