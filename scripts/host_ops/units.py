"""Release-owned launchd unit table: each unit's name, argv, env and restart watch prefixes.

`python -m scripts.host_ops.units render --inputs <json> --out <dir>` writes `<dir>/units.json`,
which `node_entry.py --unit <name> [--instance <id>]` reads from `<release>/.meiva-units/`.
`{release}` in a value is the resolved release directory. A unit restarts on a switch when the
release diff touches one of its watch prefixes: a directory ending in `/`, or a file. The host
watches `""` (every switch); cloudflared and the keeper watch nothing.

The inputs file is one host's JSON object; see `Inputs`.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final, NotRequired, TypedDict

from pydantic import TypeAdapter

from services.agent_runner.host_deploy.plist import SIDECAR_MODULES

from .host_deploy.node_entry import HOST_RUNTIME_MODULE, UNITS_FORMAT

RELEASE: Final[str] = "{release}"
BRIDGE_MODULE: Final[str] = "services.external_bridge"
KEEPER_MODULE: Final[str] = "services.agent_runner.tailscale_keeper.keeper"
_PYTHON: Final[str] = f"{RELEASE}/.venv/bin/python"
_LOOPBACK: Final[str] = "127.0.0.1"

# Every Python unit runs `node_entry.py` from the release on the locked environment.
SHARED_PYTHON_WATCH: Final[tuple[str, ...]] = (
    "pyproject.toml",
    "uv.lock",
    "scripts/host_ops/host_deploy/node_entry.py",
)
_BASE: Final[tuple[str, ...]] = (
    "base/__init__.py",
    "base/host/",
    "base/log/",
    "base/native_process/",
)
_BROWSER: Final[tuple[str, ...]] = (
    *_BASE,
    "base/api_contracts/",
    "base/clock/",
    "base/cluster/",
    "base/paths/",
    "base/telemetry/",
    "services/desktop/browser/",
    "services/desktop/sidecar_launch.py",
)
# Each Python kind's measured static import closure (`scripts/tests/test_unit_watch_closure.py`).
# Keep them tight: a pty-sessions restart ends every live session.
WATCH: Final[dict[str, tuple[str, ...]]] = {
    "browser": (*_BROWSER, "base/daemon/"),
    "browser-mcp": _BROWSER,
    "computer-mcp": (
        *_BASE,
        "base/api_contracts/",
        "base/clock/",
        "base/cluster/",
        "base/db/",
        "base/paths/",
        "base/sessions/",
        "base/telemetry/",
        "services/desktop/computer/",
        "services/desktop/remote/",
        "services/desktop/sidecar_launch.py",
    ),
    "pty-sessions": (
        *_BASE,
        "base/clock/",
        "base/paths/",
        "base/sessions/",
        "services/agent_runner/pty_sessions/",
    ),
    "bridge": (
        *_BASE,
        "base/api_contracts/",
        "base/lm/",
        "base/paths/",
        "services/external_bridge/",
    ),
}
WATCH_MODULES: Final[dict[str, str]] = {
    **{kind: SIDECAR_MODULES[kind] for kind in WATCH if kind != "bridge"},
    "bridge": BRIDGE_MODULE,
}


class Bridge(TypedDict):
    provider: str
    agent: str
    args: list[str]


class Inputs(TypedDict):
    node: str
    user_home: str
    host_home: str
    path: str
    browser_port: int
    web_port: int
    node_bin: str
    host_flags: list[str]
    sidecars: list[str]
    otlp_endpoint: NotRequired[str]
    cloudflared: NotRequired[dict[str, str]]  # {"bin": ..., "config": ...}
    keeper: NotRequired[bool]
    bridges: NotRequired[list[Bridge]]


@dataclass(frozen=True, slots=True)
class Unit:
    unit: str
    instance: str | None
    label: str
    argv: list[str]
    env: dict[str, str]
    cwd: str
    watch: list[str]


def _python(kind: str, args: Sequence[str]) -> list[str]:
    return [_PYTHON, "-m", WATCH_MODULES[kind], *args]


def _watch(kind: str) -> list[str]:
    return [*WATCH[kind], *SHARED_PYTHON_WATCH]


def build(inputs: Inputs) -> list[Unit]:
    """Every unit one host runs, in a stable order."""
    node, home, user = inputs["node"], inputs["host_home"], inputs["user_home"]
    otlp = inputs.get("otlp_endpoint")
    base_env = {"HOME": user, "PATH": inputs["path"]}
    py_env = {**base_env, "MEIVA_HOME": home, "PYTHONPATH": RELEASE}
    host_env = {**base_env, "MEIVA_HOME": f"{user}/.meiva", "PYTHONPATH": RELEASE}
    if otlp is not None:
        host_env["MEIVA_OTEL_ENDPOINT"] = otlp
    host_argv = [
        *(_PYTHON, "-m", HOST_RUNTIME_MODULE, "--home", home, "--config", f"{home}/host.json"),
        *("--browser-host", _LOOPBACK, "--browser-port", str(inputs["browser_port"])),
        *("--browser-token-file", f"{home}/node-gateway.token"),
        *("--browser-session-db", f"{home}/state/node-browser-sessions.sqlite3"),
        *inputs["host_flags"],
    ]
    units = [Unit("host", None, f"io.meiva.host.{node}", host_argv, host_env, home, [""])]
    for kind in inputs["sidecars"]:
        args, env = ["--home", home], dict(py_env)
        if kind in {"browser", "browser-mcp"}:
            args += ["--cdp-port", "9222"]
        if kind == "browser":
            args += ["--chrome-profile", f"{user}/.meiva/chrome-profile"]
        if kind != "pty-sessions":
            env["MEIVA_MACHINE_NAME"] = node
        if kind in {"browser-mcp", "computer-mcp"}:
            args += ["--machine-name", node]
            if otlp is not None:
                args += ["--otlp-endpoint", otlp]
                env |= {
                    "MEIVA_TELEMETRY_OTLP_ENABLED": "true",
                    "MEIVA_TELEMETRY_OTLP_ENDPOINT": otlp,
                }
        if kind == "computer-mcp":
            env["MEIVA_PERMISSIONS_HELPER_ENABLED"] = "true"
        label = f"io.meiva.host.{node}.sidecar.{kind}"
        units.append(Unit(kind, None, label, _python(kind, args), env, home, _watch(kind)))
    web_env = {
        **base_env,
        "NODE_ENV": "production",
        "NEXT_TELEMETRY_DISABLED": "1",
        "MEIVA_NODE_GATEWAY_URL": f"http://{_LOOPBACK}:{inputs['browser_port']}",
    }
    web_argv = [inputs["node_bin"], "./node_modules/next/dist/bin/next", "start"]
    web_argv += ["-H", _LOOPBACK, "-p", str(inputs["web_port"])]
    units.append(
        Unit(
            "web", None, f"io.meiva.web.{node}", web_argv, web_env, f"{RELEASE}/ui/web", ["ui/web/"]
        )
    )
    if (cf := inputs.get("cloudflared")) is not None:
        argv = [cf["bin"], "tunnel", "--config", cf["config"], "--no-autoupdate", "run"]
        label = f"io.meiva.host.{node}.sidecar.cloudflared"
        units.append(Unit("cloudflared", None, label, argv, dict(base_env), home, []))
    if inputs.get("keeper", False):
        argv = [_PYTHON, "-m", KEEPER_MODULE]
        label = f"io.meiva.host.{node}.tailscale-keeper"
        units.append(Unit("tailscale-keeper", None, label, argv, dict(py_env), home, []))
    for bridge in inputs.get("bridges", []):
        provider, agent = bridge["provider"], bridge["agent"]
        env = {"MEIVA_HOME": home, "PYTHONPATH": RELEASE, "PYTHONUNBUFFERED": "1"}
        argv = _python("bridge", ["--provider", provider, *bridge["args"]])
        label = f"io.meiva.bridge.{provider}.{agent}"
        units.append(
            Unit("bridge", f"{provider}.{agent}", label, argv, env, home, _watch("bridge"))
        )
    return units


def render(inputs: Inputs, out: Path) -> Path:
    """Write `units.json` for one host into `out` and return its path."""
    out.mkdir(parents=True, exist_ok=True)
    document = {"format": UNITS_FORMAT, "units": [asdict(unit) for unit in build(inputs)]}
    target = out / "units.json"
    _ = target.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", "utf-8")
    return target


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.host_ops.units")
    commands = parser.add_subparsers(dest="command", required=True)
    render_cmd = commands.add_parser("render", help="write units.json for one host")
    _ = render_cmd.add_argument("--inputs", type=Path, required=True)
    _ = render_cmd.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    inputs_path: Path = args.inputs  # pyright: ignore[reportAny]
    out: Path = args.out  # pyright: ignore[reportAny]
    inputs = TypeAdapter(Inputs).validate_json(inputs_path.read_bytes())
    print(render(inputs, out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
