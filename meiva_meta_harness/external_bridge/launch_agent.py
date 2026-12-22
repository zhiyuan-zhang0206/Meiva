"""The LaunchAgent that keeps this machine's one Bridge process running."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from base.host.env.process_lifecycle import SERVICE_UNIT_LIFECYCLE
from base.host.env.processes import BASE_OS_KEYS
from base.host.system.launchd import render_unit_plist

# meiva:note
# Release activation finds `meiva.bridge.*` units and moves them to the new release's interpreter.
BRIDGE_LABEL: Final[str] = "meiva.bridge.local"
_SESSION_HOME_KEYS = frozenset({"PATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME"})
_LIFECYCLE: Mapping[str, object] = {"LimitLoadToSessionType": "Aqua", **SERVICE_UNIT_LIFECYCLE}


@dataclass(frozen=True, slots=True)
class BridgeLaunch:
    """What the machine's Bridge connects to and where it keeps its state."""

    bridge_url: str
    token_file: Path
    state_dir: Path

    def arguments(self) -> tuple[str, ...]:
        return (
            "--bridge-url",
            self.bridge_url,
            "--token-file",
            str(self.token_file),
            "--state-dir",
            str(self.state_dir),
        )


def render_bridge_plist(
    launch: BridgeLaunch, *, python_bin: Path, user_home: Path, environ: Mapping[str, str]
) -> bytes:
    logs = launch.state_dir / "logs"
    kept = BASE_OS_KEYS | _SESSION_HOME_KEYS
    return render_unit_plist(
        label=BRIDGE_LABEL,
        program_arguments=(
            # The release directory itself, not the `current` link that later releases move.
            str(python_bin.parent.resolve() / python_bin.name),
            *("-I", "-B", "-u", "-X", "utf8", "-m", "meiva_meta_harness.external_bridge"),
            *launch.arguments(),
        ),
        working_directory=launch.state_dir,
        stdout_path=logs / f"{BRIDGE_LABEL}.stdout.log",
        stderr_path=logs / f"{BRIDGE_LABEL}.stderr.log",
        environment={
            **{key: value for key, value in environ.items() if key in kept and value.strip()},
            "HOME": str(user_home.resolve()),
        },
        lifecycle=_LIFECYCLE,
    )
