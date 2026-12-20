"""Run against the two final-path, frozen wheel selections built for release verification."""

import os
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("unit", "script"),
    [
        (
            "meiva-meta-harness",
            """
from meiva_meta_harness.agent_host.invocation.host_runtime import __main__
from meiva_meta_harness import browser_http
from meiva_meta_harness.browser_http.external_mcp import router
from meiva_meta_harness.deploy_tools import cli
from importlib.util import find_spec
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
    root = os.environ.get("MEIVA_TEST_INSTALLED_UNITS")
    if root is None:
        pytest.skip("Build both frozen selections and set MEIVA_TEST_INSTALLED_UNITS")
    executable = Path(root) / unit / "releases/proof/.venv/bin/python"
    shared = """
from importlib.metadata import distributions as installed
from pathlib import Path
from base.native_process.loaded_commit import LoadedCommit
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
