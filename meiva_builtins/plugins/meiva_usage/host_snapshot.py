# meiva:link meiva_builtins/plugins/meiva_usage/README.md

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from base.api_contracts.status import (
    SubscriptionAccount,
    SubscriptionBalance,
    SubscriptionProvider,
    SubscriptionWindow,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.private_storage import write_private_bytes
from meiva_builtins.plugins.meiva_usage.parsers import parse_codex_subscription_windows
from meiva_builtins.plugins.meiva_usage.probes import (
    antigravity,
    capture_usage_panel,
    claude,
    default_codex_rpc_runner,
)
from meiva_builtins.plugins.meiva_usage.types import (
    RateWindow,
    UsageProbeError,
    WindowPair,
    parse_timestamp_opt,
)
from services.agent_runner.agent_host.invocation.owner_runtime.host_db import (
    ensure_host_db,
    host_db_connection,
    upsert_subscription_balance,
)

_MAX_CAPTURE = 262_144
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f]")
_AGY_GROUPS: Mapping[str, Literal["gemini", "claude_gpt"]] = {
    "gemini models": "gemini",
    "claude and gpt models": "claude_gpt",
}
_AGY_WINDOWS: Mapping[str, tuple[Literal["session", "weekly"], int]] = {
    "5h": ("session", 300),
    "weekly": ("weekly", 10080),
}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class _Arguments(argparse.Namespace):
    host_home: Path
    node: str
    account: str
    provider: SubscriptionProvider
    observed_at: datetime | None
    managed_codex_home: Path | None
    managed_codex_executable: Path | None
    managed_claude_home: Path | None
    managed_antigravity_home: Path | None
    managed_antigravity_executable: Path | None
    valid_minutes: int
    antigravity_json: bool


def _window(
    value: RateWindow,
    group: Literal["default", "gemini", "claude_gpt"],
    name: Literal["primary", "secondary", "session", "weekly"],
) -> SubscriptionWindow:
    return SubscriptionWindow(
        group=group,
        name=name,
        remaining_percent=100 - value.used_percent,
        duration_minutes=value.window_minutes,
        resets_at=value.resets_at,
    )


def _pair(
    value: WindowPair | None, group: Literal["default", "gemini", "claude_gpt"]
) -> tuple[SubscriptionWindow, ...]:
    if value is None:
        return ()
    short = () if value.session is None else (_window(value.session, group, "session"),)
    long = () if value.weekly is None else (_window(value.weekly, group, "weekly"),)
    return (*short, *long)


def _codex_windows(result: Mapping[str, object]) -> tuple[SubscriptionWindow, ...]:
    primary, secondary = parse_codex_subscription_windows(result)
    first = () if primary is None else (_window(primary, "default", "primary"),)
    second = () if secondary is None else (_window(secondary, "default", "secondary"),)
    return (*first, *second)


def _antigravity_groups(payload: object) -> list[object]:
    if not is_object_dict(payload) or payload.get("status") != "SUCCESS":
        raise UsageProbeError("Antigravity quota read did not succeed")
    turns = payload.get("num_turns", 0)
    command = payload.get("command")
    if type(turns) is not int or turns != 0 or not is_object_dict(command):
        raise UsageProbeError("Antigravity result is not a quota-only response")
    data = command.get("data")
    if command.get("name") != "usage" or not is_object_dict(data):
        raise UsageProbeError("Antigravity result is missing its usage data")
    groups = data.get("groups")
    if not is_object_list(groups):
        raise UsageProbeError("Antigravity result is missing quota groups")
    return groups


def _antigravity_window(
    bucket: object, group: Literal["gemini", "claude_gpt"], observed_at: datetime
) -> SubscriptionWindow | None:
    if not is_object_dict(bucket) or bucket.get("disabled") is True:
        return None
    window = bucket.get("window")
    fraction = bucket.get("remaining_fraction")
    if (
        not isinstance(window, str)
        or window not in _AGY_WINDOWS
        or isinstance(fraction, bool)
        or not isinstance(fraction, (int, float))
        or not 0 <= fraction <= 1
    ):
        return None
    reset = parse_timestamp_opt(bucket.get("reset_time"))
    if reset == _EPOCH:
        reset = None
    if reset is not None and reset <= observed_at:
        return None
    name, minutes = _AGY_WINDOWS[window]
    return SubscriptionWindow(
        group=group,
        name=name,
        remaining_percent=fraction * 100,
        duration_minutes=minutes,
        resets_at=reset,
    )


def _antigravity_windows(capture: str, observed_at: datetime) -> tuple[SubscriptionWindow, ...]:
    windows: list[SubscriptionWindow] = []
    for group in _antigravity_groups(object_of(json.loads, capture)):
        if not is_object_dict(group):
            continue
        name, buckets = group.get("name"), group.get("buckets")
        if not isinstance(name, str) or not is_object_list(buckets):
            continue
        slot = _AGY_GROUPS.get(name.strip().lower())
        if slot is not None:
            windows.extend(
                window
                for bucket in buckets
                if (window := _antigravity_window(bucket, slot, observed_at)) is not None
            )
    return tuple(windows)


def build_snapshot(
    account: SubscriptionAccount,
    node: str,
    capture: str,
    observed_at: datetime,
    valid_for: timedelta,
    *,
    antigravity_json: bool = False,
) -> SubscriptionBalance:
    if antigravity_json:
        if account.provider != "antigravity":
            raise ValueError("The Antigravity JSON format requires an Antigravity account")
        windows = _antigravity_windows(capture, observed_at)
    elif account.provider == "codex":
        result = object_of(json.loads, capture)
        if not is_object_dict(result):
            raise UsageProbeError("Codex quota read returned an invalid result")
        windows = _codex_windows(result)
    else:
        if _CONTROL.search(capture):
            raise UsageProbeError("Expected the resolved usage panel text")
        if account.provider == "claude":
            windows = _pair(claude.parse_usage_panel(capture, observed_at), "default")
        else:
            groups = antigravity.parse_usage_panel(capture, observed_at) or {}
            windows = (
                *_pair(groups.get("GEMINI MODELS"), "gemini"),
                *_pair(groups.get("CLAUDE AND GPT MODELS"), "claude_gpt"),
            )
    return _snapshot(account, node, observed_at, valid_for, windows)


def _snapshot(
    account: SubscriptionAccount,
    node: str,
    observed_at: datetime,
    valid_for: timedelta,
    windows: tuple[SubscriptionWindow, ...],
) -> SubscriptionBalance:
    if not windows:
        raise UsageProbeError("No subscription windows were present in the provider reading")
    return SubscriptionBalance(
        node=node,
        provider=account.provider,
        account=account.account,
        observed_at=observed_at,
        expires_at=observed_at + valid_for,
        windows=windows,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Publish an official subscription reading locally."
    )
    home_group = parser.add_mutually_exclusive_group(required=True)
    _ = home_group.add_argument("--host-home", dest="host_home", type=Path)
    _ = home_group.add_argument("--owner-home", dest="host_home", type=Path, help=argparse.SUPPRESS)
    _ = parser.add_argument("--node", required=True)
    _ = parser.add_argument("--account", required=True)
    _ = parser.add_argument("--provider", choices=("codex", "claude", "antigravity"), required=True)
    _ = parser.add_argument("--observed-at", type=datetime.fromisoformat)
    _ = parser.add_argument("--managed-codex-home", type=Path)
    _ = parser.add_argument("--managed-codex-executable", type=Path)
    _ = parser.add_argument("--managed-claude-home", type=Path)
    _ = parser.add_argument("--managed-antigravity-home", type=Path)
    _ = parser.add_argument("--managed-antigravity-executable", type=Path)
    _ = parser.add_argument("--valid-minutes", type=int, default=30)
    _ = parser.add_argument("--antigravity-json", action="store_true")
    args = parser.parse_args(namespace=_Arguments())
    try:
        account = SubscriptionAccount(account=args.account, provider=args.provider)
        _run(
            args,
            account,
            lambda: datetime.now(UTC),
            sys.stdin.buffer.read,
            os.environ,
        )
    except (OSError, ValueError, UsageProbeError):
        _ = sys.stderr.write("Unable to publish the subscription reading.\n")
        return 1
    return 0


def _require_pair[T](first: T | None, second: T | None, message: str) -> tuple[T, T]:
    if first is None or second is None:
        raise ValueError(message)
    return first, second


def _run_managed(
    args: _Arguments,
    account: SubscriptionAccount,
    clock: Callable[[], datetime],
    environ: Mapping[str, str],
) -> bool:
    runtime_path = environ.get("PATH", os.defpath)
    if args.managed_codex_home is not None or args.managed_codex_executable is not None:
        if args.observed_at is not None or args.antigravity_json:
            raise ValueError("Managed Codex collection requires its exact home and executable")
        codex_home, codex_exe = _require_pair(
            args.managed_codex_home,
            args.managed_codex_executable,
            "Managed Codex collection requires its exact home and executable",
        )
        _collect_codex(
            args.host_home,
            account,
            args.node,
            codex_home,
            codex_exe,
            clock,
            args.valid_minutes,
            runtime_path,
        )
        return True
    if args.managed_claude_home is not None:
        if args.observed_at is not None or args.antigravity_json:
            raise ValueError("Managed Claude collection does not accept an imported timestamp")
        _collect_claude(
            args.host_home,
            account,
            args.node,
            args.managed_claude_home,
            clock,
            args.valid_minutes,
            environ,
        )
        return True
    if args.managed_antigravity_home is not None or args.managed_antigravity_executable is not None:
        if args.observed_at is not None:
            raise ValueError(
                "Managed Antigravity collection requires its exact home and executable"
            )
        agy_home, agy_exe = _require_pair(
            args.managed_antigravity_home,
            args.managed_antigravity_executable,
            "Managed Antigravity collection requires its exact home and executable",
        )
        _collect_antigravity(
            args.host_home,
            account,
            args.node,
            agy_home,
            agy_exe,
            clock,
            args.valid_minutes,
            runtime_path,
        )
        return True
    return False


def _run(
    args: _Arguments,
    account: SubscriptionAccount,
    clock: Callable[[], datetime],
    read_capture: Callable[[int], bytes],
    environ: Mapping[str, str],
) -> None:
    if _run_managed(args, account, clock, environ):
        return
    if args.observed_at is None:
        raise ValueError("An imported capture requires its original observation time")
    publish_snapshot(
        args.host_home,
        account,
        args.node,
        read_capture(_MAX_CAPTURE + 1),
        args.observed_at,
        args.valid_minutes,
        antigravity_json=args.antigravity_json,
    )


def _collect_claude(
    home: Path,
    account: SubscriptionAccount,
    node: str,
    user_home: Path,
    clock: Callable[[], datetime],
    valid_minutes: int,
    environ: Mapping[str, str],
) -> None:
    valid_for = _validate_destination(home, valid_minutes)
    if account.provider != "claude":
        raise ValueError("Managed Claude collection is only available for Claude")
    if not user_home.is_absolute() or not user_home.is_dir() or user_home.resolve() != user_home:
        raise ValueError("Expected the exact managed Claude user home")
    observed_at = clock()
    pair = capture_usage_panel(
        ("claude", "--no-chrome", "--strict-mcp-config", "--setting-sources", "", "--tools", ""),
        user_home=user_home,
        environ=environ,
        parse=lambda text: claude.parse_usage_panel(text, observed_at),
    )
    windows = _pair(pair, "default")
    _write_snapshot(home, _snapshot(account, node, clock(), valid_for, windows))


def _collect_antigravity(
    home: Path,
    account: SubscriptionAccount,
    node: str,
    provider_home: Path,
    executable: Path,
    clock: Callable[[], datetime],
    valid_minutes: int,
    runtime_path: str,
) -> None:
    valid_for = _validate_destination(home, valid_minutes)
    if account.provider != "antigravity":
        raise ValueError("Managed Antigravity collection is only available for Antigravity")
    if (
        not provider_home.is_absolute()
        or not provider_home.is_dir()
        or provider_home.resolve() != provider_home
    ):
        raise ValueError("Expected the exact managed Antigravity profile directory")
    if (
        not executable.is_absolute()
        or not executable.is_file()
        or not os.access(executable, os.X_OK)
    ):
        raise ValueError("Expected the managed Antigravity executable")
    proc = subprocess.run(  # noqa: S603 - configured local Antigravity binary with fixed /usage argv
        [str(executable), "-p", "/usage", "--output-format", "json", "--mode", "plan"],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
        env={"HOME": str(provider_home), "PATH": runtime_path},
    )
    if proc.returncode != 0:
        raise UsageProbeError("Antigravity quota read failed")
    observed_at = clock()
    windows = _antigravity_windows(proc.stdout, observed_at)
    _write_snapshot(home, _snapshot(account, node, observed_at, valid_for, windows))


def _collect_codex(
    home: Path,
    account: SubscriptionAccount,
    node: str,
    provider_home: Path,
    executable: Path,
    clock: Callable[[], datetime],
    valid_minutes: int,
    runtime_path: str,
) -> None:
    valid_for = _validate_destination(home, valid_minutes)
    if account.provider != "codex":
        raise ValueError("Managed app-server collection is only available for Codex")
    if (
        not provider_home.is_absolute()
        or not provider_home.is_dir()
        or provider_home.resolve() != provider_home
    ):
        raise ValueError("Expected the exact managed Codex profile directory")
    if (
        not executable.is_absolute()
        or not executable.is_file()
        or not os.access(executable, os.X_OK)
    ):
        raise ValueError("Expected the managed Codex executable")
    result = default_codex_rpc_runner(
        provider_home,
        {"HOME": str(home), "PATH": runtime_path, "LANG": "C", "LC_ALL": "C"},
        pinned_executable=executable,
    )
    _write_snapshot(home, _snapshot(account, node, clock(), valid_for, _codex_windows(result)))


def publish_snapshot(
    home: Path,
    account: SubscriptionAccount,
    node: str,
    capture: bytes,
    observed_at: datetime,
    valid_minutes: int,
    *,
    antigravity_json: bool = False,
) -> None:
    valid_for = _validate_destination(home, valid_minutes)
    if len(capture) > _MAX_CAPTURE:
        raise ValueError("Subscription capture is too large")
    result = build_snapshot(
        account, node, capture.decode(), observed_at, valid_for, antigravity_json=antigravity_json
    )
    _write_snapshot(home, result)


def _validate_destination(home: Path, valid_minutes: int) -> timedelta:
    if not home.is_absolute() or home.resolve(strict=True) != home:
        raise ValueError("Invalid host home")
    if not 1 <= valid_minutes <= 1440:
        raise ValueError("Invalid subscription freshness period")
    return timedelta(minutes=valid_minutes)


def _write_snapshot(home: Path, result: SubscriptionBalance) -> None:
    destination = home / "subscription-balances" / f"{result.provider}-{result.account}.json"
    write_private_bytes(destination, result.model_dump_json().encode())
    state_dir = home / "state"
    if state_dir.is_dir():
        host_db = ensure_host_db(state_dir)
        with host_db_connection(host_db) as conn:
            _ = upsert_subscription_balance(conn, result)


if __name__ == "__main__":
    raise SystemExit(main())
