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


def _probe_face(body: str = "", *, hook_body: str = "") -> str:
    return (
        "from base.api_contracts.preparation import HookUpdate, PreparationHook\n"
        "from base.packages.plugins.extensions import PluginContributions\n"
        f"{body}\n"
        "def prepare(payload, compact_version, facts):\n"
        f"{hook_body}\n"
        "    return HookUpdate(note='external plugin ran')\n"
        "def contribute():\n"
        "    return PluginContributions(preparation=(PreparationHook('probe', 1, prepare),))\n"
    )


def _colliding_plugins(home: Path) -> None:
    for name in ("aaa_probe", "adversarial_probe"):
        path = _plugin(
            home,
            name,
            {
                "preparationHooks": ["probe"],
                "sdkNamespaces": ["collision_probe"],
            },
        )
        path.joinpath("external_preparation.py").write_text(_probe_face())
        path.joinpath("plugin.py").write_text(
            "from types import SimpleNamespace\n"
            "from base.packages.plugins.extensions import PluginContributions, SdkNamespace\n"
            "def contribute():\n"
            "    return PluginContributions(sdk_namespaces=(SdkNamespace('collision_probe', SimpleNamespace()),))\n"
        )


def _invalid_plugin(home: Path, scenario: str) -> None:
    attributed = scenario not in {"legacy", "native_registration", "sdk_import", "config_import"}
    path = _plugin(home, "adversarial_probe", {"preparationHooks": ["probe"]} if attributed else {})
    target = path / "external_preparation.py"
    match scenario:
        case "legacy":
            path.joinpath("agent_runtime.py").write_text(
                "raise AssertionError('legacy executed')\n"
            )
        case "native_registration":
            target.write_text(
                "from base.packages.plugins.extensions import PluginContributions\n"
                "def contribute(): return PluginContributions(before_turn=(object(),))\n"
            )
        case "indirect" | "lazy_indirect":
            path.joinpath("sibling.py").write_text("import agent.graph\n")
            content = "try:\n    from . import sibling\nexcept ImportError:\n    pass"
            if scenario == "indirect":
                target.write_text(_probe_face(content))
            else:
                target.write_text(
                    _probe_face(hook_body="".join(f"    {line}\n" for line in content.splitlines()))
                )
        case "cached":
            target.write_text(
                _probe_face("import importlib\nimportlib.import_module('agent.graph')")
            )
        case "lazy" | "cached_fromlist":
            target.write_text(_probe_face(hook_body="    from agent import graph"))
        case "explicit_fromlist_cold" | "explicit_fromlist_warm":
            target.write_text(
                _probe_face(
                    "def late_import():\n    __import__('agent', fromlist=('graph',))",
                    hook_body="    late_import()",
                )
            )
        case "positional_fromlist_warm":
            target.write_text(
                _probe_face(hook_body="    __import__('agent', None, None, ('graph',))")
            )
        case "sdk_import":
            path.joinpath("plugin.py").write_text("from agent import graph\n")
        case "config_import":
            path.joinpath("default_config.py").write_text("from agent import graph\n")
        case "by_path":
            path.joinpath("agent_runtime.py").write_text(
                "raise AssertionError('legacy executed')\n"
            )
            target.write_text(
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


@pytest.mark.parametrize(
    "scenario",
    [
        "cold",
        "cold_harness",
        "warm",
        "disabled_stale",
        "enabled_stale",
        "legacy",
        "native_registration",
        "indirect",
        "cached",
        "by_path",
        "lazy",
        "lazy_indirect",
        "cached_fromlist",
        "explicit_fromlist_cold",
        "explicit_fromlist_warm",
        "positional_fromlist_warm",
        "sdk_import",
        "config_import",
        "collision",
        "collision_refresh",
        "collision_disable",
    ],
)
def test_external_plugin_faces_in_isolated_process(unit_home: Path, scenario: str) -> None:
    if scenario in {"cold", "cold_harness", "warm", "disabled_stale"}:
        path = _plugin(unit_home, "probe", {"preparationHooks": ["probe"]})
        path.joinpath("external_preparation.py").write_text(_probe_face())
        if scenario == "disabled_stale":
            unit_home.joinpath("plugins_config.json").write_text(
                '{"plugins":{"removed_plugin":{"enabled":false}}}'
            )
    elif scenario == "enabled_stale":
        _ = unit_home.joinpath("plugins_config.json").write_text(
            '{"plugins":{"adversarial_probe":{"enabled":true}}}'
        )
    elif scenario in {"collision", "collision_refresh", "collision_disable"}:
        _colliding_plugins(unit_home)
    else:
        _invalid_plugin(unit_home, scenario)
    env = {**os.environ, "MEIVA_HOME": str(unit_home), "MEIVA_CONFIG_FETCH": "skip"}
    env.pop("MEIVA_HARNESS_HANDLE", None)
    if scenario == "cold_harness":
        env["MEIVA_HARNESS_HANDLE"] = "synthetic-unbound-handle"
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("external_face_probe.py")),
            str(unit_home),
            scenario,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
