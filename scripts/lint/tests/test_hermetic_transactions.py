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
            import time

            with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                time.sleep(1)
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

            async def f():
                with HOST_DB.write(database, darwin=False, timeout_s=1) as conn:
                    result = await llm.ainvoke([prompt])
            """,
            "LLM / Runnable async invocation (llm.ainvoke)",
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
        import time

        with self._state.registry.write():
            time.sleep(0.01)  # hermetic-tx-ok: deliberate lock contention test
        """,
    ],
)
def test_allowed_cases_clean(snippet: str) -> None:
    errors = _lint.scan_source(textwrap.dedent(snippet))
    assert errors == []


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


def test_main_rejects_missing_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert _lint.main(["nonexistent_path_xyz.py"]) == 1
    assert "error: target path(s) not found" in capsys.readouterr().err


@pytest.mark.parametrize(
    "context",
    [
        "HOST_DB.write(database, darwin=darwin, timeout_s=timeout)",
        "self._state.registry.write()",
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
    ],
)
def test_other_contexts_do_not_hold_the_sqlite_write_lock(context: str) -> None:
    assert _lint.scan_source(f"with {context}:\n    time.sleep(1)\n") == []
