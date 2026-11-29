from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def _plugin(home: Path, name: str, contributions: dict[str, object]) -> Path:
    root = home / "plugins" / name
    root.mkdir(parents=True)
    root.joinpath("meiva-plugin.json").write_text(
        json.dumps(
            {
                "apiVersion": 2,
                "name": name,
                "version": "1.0.0",
                "engines": {"meiva": ">=0.1.0"},
                "contributions": contributions,
            }
        )
    )
    root.joinpath("plugin.py").write_text(
        "from base.packages.plugins.extensions import PluginContributions\n"
        "def contribute(): return PluginContributions()\n"
    )
    return root


def _probe_face(body: str = "") -> str:
    return (
        "from base.api_contracts.preparation import HookUpdate, PreparationHook\n"
        "from base.packages.plugins.extensions import PluginContributions\n"
        f"{body}\n"
        "def prepare(payload, compact_version, facts):\n"
        "    return HookUpdate(note='external plugin ran')\n"
        "def contribute():\n"
        "    return PluginContributions(preparation=(PreparationHook('probe', 1, prepare),))\n"
    )


@pytest.mark.parametrize(
    "scenario", ["cold", "warm", "legacy", "native_registration", "indirect", "cached", "by_path"]
)
def test_external_plugin_faces_in_isolated_process(unit_home: Path, scenario: str) -> None:
    if scenario in {"cold", "warm"}:
        path = _plugin(unit_home, "probe", {"preparationHooks": ["probe"]})
        path.joinpath("external_preparation.py").write_text(_probe_face())
    else:
        contributions: dict[str, object] = (
            {"preparationHooks": ["probe"]} if scenario in {"indirect", "cached", "by_path"} else {}
        )
        path = _plugin(unit_home, "adversarial_probe", contributions)
        match scenario:
            case "legacy":
                path.joinpath("agent_runtime.py").write_text(
                    "raise AssertionError('legacy executed')\n"
                )
            case "native_registration":
                path.joinpath("external_preparation.py").write_text(
                    "from base.packages.plugins.extensions import PluginContributions\n"
                    "def contribute(): return PluginContributions(before_turn=(object(),))\n"
                )
            case "indirect":
                path.joinpath("sibling.py").write_text("import agent.graph\n")
                path.joinpath("external_preparation.py").write_text(
                    _probe_face("try:\n    from . import sibling\nexcept ImportError:\n    pass")
                )
            case "cached":
                path.joinpath("external_preparation.py").write_text(
                    _probe_face("import importlib\nimportlib.import_module('agent.graph')")
                )
            case "by_path":
                path.joinpath("agent_runtime.py").write_text(
                    "raise AssertionError('legacy executed')\n"
                )
                path.joinpath("external_preparation.py").write_text(
                    _probe_face(
                        "import importlib.util\nfrom pathlib import Path\n"
                        "spec = importlib.util.spec_from_file_location("
                        "'hidden_face', Path(__file__).with_name('agent_runtime.py'))\n"
                        "try:\n    spec.loader.exec_module(importlib.util.module_from_spec(spec))\n"
                        "except ImportError:\n    pass"
                    )
                )
            case _:
                raise ValueError(f"unknown isolation scenario {scenario!r}")
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("external_face_probe.py")),
            str(unit_home),
            scenario,
        ],
        env={**os.environ, "MEIVA_HOME": str(unit_home), "MEIVA_CONFIG_FETCH": "skip"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
