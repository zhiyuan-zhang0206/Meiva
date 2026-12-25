# meiva:note
# Pure harness CLI update policy: shared command/inspector protocols, result type,
# version retention constant, secret redaction, required-flag matching, allowlisted
# environment filtering, and npm recovery command formatting.
# meiva:link base/lm/harness/docs/cli-convergence.md

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from base.host.env.processes import NETWORK_PROXY_KEYS, TEMP_DIR_KEYS
from meiva_meta_harness.host.env.harness.catalog import HarnessSpec

CLAUDE_VERSION_RETENTION = 2

BASE_UPDATE_ENV_KEYS: frozenset[str] = (
    frozenset({"PATH", "HOME"}) | frozenset(TEMP_DIR_KEYS) | NETWORK_PROXY_KEYS
)
CLI_HOME_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "codex": ("CODEX_HOME",),
    "agy": ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"),
}
VERSION_FILENAME_PATTERN = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?$")
_SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class ShellRunner(Protocol):
    def __call__(
        self, command: str, *, timeout: float, env: Mapping[str, str]
    ) -> CommandResult: ...


class InUseInspector(Protocol):
    def __call__(self, versions_dir: Path, /) -> set[Path] | None: ...


def npm_recovery_command(harness: HarnessSpec, version: str, *, prefix: str = "") -> str:
    if harness.installer.kind != "npm":
        raise ValueError(f"npm recovery requires npm installer; got {harness.cli}")
    if not version:
        raise ValueError(f"npm recovery requires a non-empty version; got {version!r}")
    where = f" --prefix {prefix}" if prefix else ""
    return f"npm install -g{where} {harness.installer.target}@{shlex.quote(version)}"


def missing_required_flags(help_text: str, required_flags: tuple[str, ...]) -> tuple[str, ...]:
    missing: list[str] = []
    for flag in required_flags:
        pattern = rf"(?<![A-Za-z0-9_-]){re.escape(flag)}(?![A-Za-z0-9_-])"
        if re.search(pattern, help_text) is None:
            missing.append(flag)
    return tuple(missing)


def redact_secrets(text: str) -> str:
    return _SECRET_PATTERN.sub("sk-***", text)


def native_update_env(exec_env: Mapping[str, str], harness: HarnessSpec) -> dict[str, str]:
    """Keep only non-secret path, home, CLI home, temp, and proxy keys for native updates."""
    allowed = BASE_UPDATE_ENV_KEYS | frozenset(CLI_HOME_ENV_KEYS.get(harness.cli, ()))
    return {k: v for k, v in exec_env.items() if k in allowed}
