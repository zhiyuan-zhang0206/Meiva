"""Install and verify both frozen wheel selections in isolated virtual environments."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

_SOURCE = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    ("unit", "script"),
    [
        (
            "meiva-meta-harness",
            """
from meiva_meta_harness.external_bridge import __main__
assert not any(name.startswith((
    'meiva_meta_harness.agent_host', 'meiva_meta_harness.browser_http',
    'meiva_meta_harness.host.', 'meiva_meta_harness.host_deploy',
)) for name in sys.modules)
from meiva_meta_harness.deploy_tools.composition import host_runtime
from meiva_meta_harness import browser_http
from meiva_meta_harness.browser_http.external_mcp import router
from meiva_meta_harness.deploy_tools import cli
from importlib.util import find_spec
assert find_spec('meiva_meta_harness.harness') is None
assert all(find_spec(package) is None for package in (
    'meiva_harness', 'langgraph', 'langchain_core', 'anthropic', 'openai', 'google',
))
assert not any(name.startswith(('langchain', 'langgraph', 'anthropic', 'openai', 'google-genai'))
               or name == 'meiva-harness' for name in distributions)
assert 'meiva-meta-harness' in distributions
assert resources.joinpath('schedules/manifest.json').is_file()
""",
        ),
        (
            "meiva-harness",
            """
import meiva_harness.process
import meiva_harness.record_wire
import meiva_harness.agent.execution.child
from importlib.util import find_spec
assert find_spec('meiva_meta_harness') is None
assert 'meiva-meta-harness' not in distributions
assert {'meiva-harness', 'langgraph', 'anthropic', 'openai', 'google-genai'} <= distributions
""",
        ),
    ],
)
def test_installed_unit_resolves_only_its_payload(tmp_path: Path, unit: str, script: str) -> None:
    venv = tmp_path / unit / "releases/proof/.venv"
    installed = subprocess.run(  # noqa: S603 - frozen installation in the test's final path
        [
            "uv",
            "sync",
            "--project",
            str(_SOURCE),
            "--package",
            unit,
            "--frozen",
            "--no-default-groups",
            "--no-editable",
            "--python",
            sys.executable,
            "--reinstall-package",
            unit,
            "--reinstall-package",
            "meiva-sdk",
        ],
        cwd=_SOURCE,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)},
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr
    executable = venv / "bin/python"
    shared = """
from importlib.metadata import distributions as installed
from pathlib import Path
from base.native_process.loaded_commit import LoadedCommit
from base.api_contracts.external_bridge.wire import AdmissionReceipt
from base.api_contracts.harness.arp import jsonl
from base.host.env.harness.owned_session import OwnedSession
from base.lm.harness.antigravity import rpc
from base.lm.harness.claude import session as claude
from base.lm.harness.codex import daemon_transport, desktop
from base.lm.harness.codex import session as codex
import sys
distributions = {entry.metadata['Name'].lower() for entry in installed()}
image = LoadedCommit.capture()
resources = image.source_root
assert image.sha and image.code_version
assert resources.is_relative_to(Path(sys.prefix).resolve())
assert not any(path.endswith('tests') for path in sys.path)
assert 'meiva-sdk' in distributions
for entry in installed():
    if entry.metadata['Name'].lower().startswith('meiva-'):
        assert all('tests' not in file.parts for file in entry.files)
"""
    completed = subprocess.run(  # noqa: S603 - explicit final-path venv
        [str(executable), "-I", "-B", "-c", shared + script],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path / "foreign")},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
