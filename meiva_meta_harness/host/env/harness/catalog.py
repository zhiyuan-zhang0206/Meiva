# meiva:note
# One row per harness: the vendor command that installs it, the files that carry
# its configuration, and the stores that carry its login. `rotation` is the only
# reason the store table exists — it says whether copying a login invalidates the
# machine it came from, and `sync` withholds every store whose answer is not
# `static`.
# meiva:link meiva_meta_harness/harness/docs/harness.md

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Literal

Rotation = Literal["static", "rotating", "unknown"]
InstallKind = Literal["script", "npm"]
UpdateSource = Literal["converge", "schedule"]
OutcomeStatus = Literal["skipped_absent", "up_to_date", "updated", "failed"]


@dataclass(frozen=True)
class HarnessUpdateOutcome:
    cli: str
    status: OutcomeStatus
    previous_version: str = ""
    target_version: str = ""
    installed_version: str = ""
    binary_path: str = ""
    detail: str = ""


@dataclass(frozen=True)
class ConvergenceReport:
    outcomes: tuple[HarnessUpdateOutcome, ...] = ()

    @property
    def updated(self) -> tuple[HarnessUpdateOutcome, ...]:
        return tuple(o for o in self.outcomes if o.status == "updated")

    @property
    def failed(self) -> tuple[HarnessUpdateOutcome, ...]:
        return tuple(o for o in self.outcomes if o.status == "failed")

    @property
    def ok(self) -> bool:
        return len(self.failed) == 0


@dataclass(frozen=True)
class Store:
    path: str
    rotation: Rotation
    why: str


@dataclass(frozen=True)
class Installer:
    kind: InstallKind
    target: str
    pin_template: str = ""

    @property
    def pins(self) -> bool:
        return bool(self.pin_template)


@dataclass(frozen=True)
class HarnessSpec:
    cli: str
    runtime: str | None
    binary: str
    pinned_version: str
    installer: Installer
    config: tuple[str, ...]
    stores: tuple[Store, ...]
    needs_node: bool = False


# meiva:note
# One row per harness: the vendor command that installs it, the files that carry
# its configuration, and the stores that carry its login. `rotation` is the only
# reason the store table exists — it says whether copying a login invalidates the
# machine it came from, and `sync` withholds every store whose answer is not
# `static`. The measurements behind each verdict live in the runbook.
# meiva:link meiva_meta_harness/harness/docs/harness.md
CATALOG: dict[str, HarnessSpec] = {
    "claude": HarnessSpec(
        cli="claude",
        runtime="claude_code",
        binary="claude",
        pinned_version="2.1.346",
        installer=Installer(
            kind="script",
            target="https://claude.ai/install.sh",
            pin_template="{version}",
        ),
        config=("~/.claude/settings.json", "~/.claude/CLAUDE.md"),
        stores=(
            Store(
                path="~/.claude/.credentials.json",
                rotation="rotating",
                why=(
                    "OAuth access+refresh pair with a single-use refresh token: measured on "
                    "2026-10-19, a copy refreshed first and the machine it was copied from "
                    "could no longer authenticate. A file at this path also wins over a stale "
                    "macOS Keychain item (service 'Claude Code-credentials')."
                ),
            ),
        ),
    ),
    "codex": HarnessSpec(
        cli="codex",
        runtime="codex",
        binary="codex",
        pinned_version="0.166.0",
        installer=Installer(kind="npm", target="@openai/codex", pin_template="{version}"),
        config=("~/.codex/config.toml", "~/.codex/AGENTS.md"),
        stores=(
            Store(
                path="~/.codex/auth.json",
                rotation="unknown",
                why=(
                    "A ChatGPT login token set. The CLI writes it, and the file records no "
                    "expiry for it."
                ),
            ),
        ),
        needs_node=True,
    ),
    "agy": HarnessSpec(
        cli="agy",
        runtime="antigravity",
        binary="agy",
        pinned_version="1.4.2",
        installer=Installer(
            kind="script",
            target="https://antigravity.google/cli/install.sh",
            pin_template="",
        ),
        config=(
            "~/.gemini/antigravity-cli/settings.json",
            "~/.gemini/config/mcp_config.json",
        ),
        stores=(
            Store(
                path="~/.gemini/antigravity-cli/antigravity-oauth-token",
                rotation="unknown",
                why=(
                    "Google OAuth token blob read by the CLI at start-up (observed with lsof on "
                    "a live agy process). Stores token.access_token / token.refresh_token / "
                    "token.expiry."
                ),
            ),
        ),
    ),
    "dsh": HarnessSpec(
        cli="dsh",
        runtime=None,
        binary="dsh",
        pinned_version="0.1.5-rc.3",
        installer=Installer(kind="npm", target="@deepseek-ai/dsh", pin_template="{version}"),
        config=("${DSH_HOME:-~/.dsh}/settings.yaml",),
        stores=(
            Store(
                path="${DSH_HOME:-~/.dsh}/.credentials.yaml",
                rotation="static",
                why=(
                    "A DeepSeek API key the CLI reads from disk (refs: DEEPSEEK_API_KEY). A key "
                    "is not rotated by being used, so a copy does not invalidate the original."
                ),
            ),
        ),
        needs_node=True,
    ),
}

CLI_NAMES: tuple[str, ...] = tuple(CATALOG)


def spec(cli: str) -> HarnessSpec:
    try:
        return CATALOG[cli]
    except KeyError:
        legal = ", ".join(CLI_NAMES)
        raise ValueError(f"unknown harness {cli!r}; choose one of: {legal}") from None


def install_command(harness: HarnessSpec, version: str | None = None, *, prefix: str = "") -> str:
    # meiva:note
    # The shell command that installs `harness` at `version`. `prefix` redirects an npm
    # install away from a global root this user cannot write (a system node without sudo);
    # script installers own their own destination.
    # meiva:link meiva_meta_harness/harness/docs/harness.md
    wanted = harness.pinned_version if version is None else version
    if harness.installer.kind == "npm":
        where = f" --prefix {prefix}" if prefix else ""
        return f"npm install -g{where} {harness.installer.target}@{wanted}"
    if not harness.installer.pin_template:
        return f"curl -fsSL {harness.installer.target} | bash"
    args = harness.installer.pin_template.format(version=wanted)
    return f"curl -fsSL {harness.installer.target} | bash -s -- {args}"


_VERSION_PATTERN = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.]+)?")


def parse_cli_version(text: str) -> str:
    match = _VERSION_PATTERN.search(text)
    return match.group(0) if match else ""


def _version_key(version: str) -> tuple[tuple[int, ...], int, tuple[int | str, ...]]:
    if not version:
        return ((), 0, ())
    if "-" in version:
        core, pre = version.split("-", 1)
        nums = tuple(int(p) for p in core.split("."))
        pre_parts = tuple(int(p) if p.isdigit() else p for p in pre.split("."))
        return (nums, 0, pre_parts)
    nums = tuple(int(p) for p in version.split("."))
    return (nums, 1, ())


def needs_cli_update(harness: HarnessSpec, installed_version: str) -> bool:
    if not installed_version:
        return True
    if harness.installer.pins:
        return installed_version != harness.pinned_version
    return _version_key(installed_version) < _version_key(harness.pinned_version)


def staged_install_command(harness: HarnessSpec, staging_dir: str) -> str:
    # meiva:note
    # `https://antigravity.google/cli/install.sh` exits 0 without updating when
    # `$HOME/.local/bin/agy` already exists, and supports `--dir <path>` so we stage
    # on the same filesystem, verify `--version`, and `os.replace` atomically without
    # interrupting running `agy` processes or triggering `ETXTBSY`.
    # meiva:link meiva_meta_harness/harness/docs/harness.md
    if harness.installer.kind != "script" or harness.installer.pins:
        raise ValueError(f"staged install requires unpinned script installer; got {harness.cli}")
    return f"curl -fsSL {harness.installer.target} | bash -s -- --dir {shlex.quote(staging_dir)}"
