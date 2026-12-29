"""`import meiva` must not load the LM stack — startup-path laziness.

Every exec child pays `import meiva` before any user code runs; that import must
stop at the config/effort layer and never pull langchain / langgraph /
langsmith or the provider API (`meiva_harness.lm.provider_api`). The attachment
constants live in an import-free leaf (`base.lm.attach.constants`) precisely
so the SDK surfaces do not drag the LangChain-backed packing machinery in.

The probe runs in a clean subprocess (isolated interpreter, agent-launch env
vars stripped) and reports every forbidden module left in `sys.modules`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import cast

_REPO_ROOT = Path(__file__).resolve().parents[6]

# Agent-launch markers: with MEIVA_AGENT_ID forwarded, `import meiva` self-loads
# plugin namespaces (`agent_identity.is_launched_child`), inflating the import by ~13MB
# and adding plugin modules. A boot measurement must strip
# them — mirroring measure-boot.sh's clean env.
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
    }
)

# Prefix match covers the module and any submodule under each name.
_FORBIDDEN_PREFIXES = (
    "langchain",
    "langgraph",
    "langsmith",
    "meiva_harness.lm.provider_api",
    "base.packages.skills.indexing",
)


def _probe() -> None:
    root = sys.argv[1]
    raw_prefixes = cast("object", json.loads(sys.argv[2]))
    assert isinstance(raw_prefixes, list)
    items = cast("list[object]", raw_prefixes)
    prefixes = tuple(item for item in items if isinstance(item, str))
    assert len(prefixes) == len(items)
    sys.path.insert(0, root)
    import meiva

    assert sys.modules["meiva"] is meiva

    bad = sorted(name for name in sys.modules if name.startswith(prefixes))
    print(json.dumps(bad))


def test_import_meiva_clean_does_not_load_the_lm_stack_or_skill_scanner() -> None:
    env = {key: value for key, value in os.environ.items() if key not in _CLEAN_ENV_STRIP}
    proc = subprocess.run(  # noqa: S603 — fixed argv, sys.executable is trusted
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(Path(__file__)),
            str(_REPO_ROOT),
            json.dumps(_FORBIDDEN_PREFIXES),
        ],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    loaded = cast("object", json.loads(proc.stdout.strip().splitlines()[-1]))
    assert loaded == [], f"`import meiva` loaded deferred modules: {loaded}"


if __name__ == "__main__":
    _probe()
