# meiva:note
# MEIVA_SDK_DISABLE removes pieces of the agent-facing SDK as it installs.
#
# Each subprocess test runs a scenario of `child_sdk_disable.py`, which imports meiva and
# installs the SDK surface under a controlled env, so the disable machinery (the first step
# of the install) sees the right state. In-process re-import is fragile because the install mutates sys.modules +
# globals and the slot holds one value; subprocess isolation is the only honest way
# to verify "agent never sees X".

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_CHILD = Path(__file__).with_name("child_sdk_disable.py")


def _run(scenario: str, *, env_disable: str | None = None) -> tuple[int, str, str]:
    env: dict[str, str] = {}
    if env_disable is not None:
        env["MEIVA_SDK_DISABLE"] = env_disable
    import tempfile

    with tempfile.TemporaryDirectory() as home:
        proc = subprocess.run(  # noqa: S603 — fixed argv, sys.executable is trusted
            [sys.executable, str(_CHILD), scenario],
            capture_output=True,
            text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": home,
                "MEIVA_HOME": home,
                **env,
                **_pass_through_env(),
            },
            check=False,
        )
    return proc.returncode, proc.stdout, proc.stderr


def _pass_through_env() -> dict[str, str]:
    """Settings requires DB / Redis URLs at import time — forward from the test env."""
    import os

    forward = ("MEIVA_DB_URL", "MEIVA_REDIS_URL")
    return {k: os.environ[k] for k in forward if k in os.environ}


def test_disable_module_hides_from_parent_and_raises_legibly_on_use() -> None:
    code, out, err = _run("module_hides_from_parent", env_disable="schedules")
    assert code == 0, err
    assert out.strip() == "ok"


def test_disable_attribute_keeps_module_removes_function() -> None:
    code, out, err = _run("attribute_keeps_module", env_disable="self.attach")
    assert code == 0, err
    assert out.strip() == "ok"


# ── apply_sdk_disable re-entrant / cumulative tests ──────────────────────


def test_apply_sdk_disable_is_cumulative() -> None:
    """New entries not in the env list are applied on top."""
    code, out, err = _run("apply_is_cumulative", env_disable="schedules")
    assert code == 0, err
    assert out.strip() == "ok"


def test_help_still_renders_when_skills_is_disabled() -> None:
    """Regression: the help renderer marks a skills container's child walk as an
    index render (so it emits no "loaded" attribution), and reaches the skills
    module to do it. `MEIVA_SDK_DISABLE=skills` deletes that global — resolving it
    by name would NameError and take down `meiva.help()` for EVERY namespace on a
    cluster running without the skills surface."""
    code, out, err = _run("help_with_skills_disabled", env_disable="skills")
    assert code == 0, err
    assert out.strip().endswith("ok")


def test_env_disable_refuses_a_framework_module() -> None:
    """Disabling framework code (identity, the surface machinery) would break the
    framework, not scope the agent's view — the SDK install fails fast instead."""
    code, _out, err = _run("noop", env_disable="sdk_surface.agent_identity")
    assert code != 0
    assert "ValueError" in err, err
    assert (
        "entry 'sdk_surface.agent_identity' names the framework module meiva.sdk_surface" in err
    ), err


def test_runtime_disable_refuses_a_framework_module_and_its_members() -> None:
    code, out, err = _run("runtime_refuses_framework_module")
    assert code == 0, err
    assert out.splitlines()[:2] == [
        "refused sdk_surface True",
        "refused sdk_surface.agent_identity.agent_id True",
    ], out
