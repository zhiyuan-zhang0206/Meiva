# meiva:link meiva_builtins/plugins/meiva_usage/README.md

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from base.api_contracts.status import (
    SubscriptionAccount,
    SubscriptionBalance,
    SubscriptionProvider,
    SubscriptionWindow,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.private_storage import write_private_bytes
from meiva_builtins.plugins.meiva_usage.parsers import (
    parse_codex_primary_window,
    parse_codex_secondary_window,
)
from meiva_builtins.plugins.meiva_usage.probes import antigravity, claude
from meiva_builtins.plugins.meiva_usage.types import RateWindow, UsageProbeError, WindowPair

_MAX_CAPTURE = 262_144
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f]")


class _Arguments(argparse.Namespace):
    owner_home: Path
    node: str
    account: str
    provider: SubscriptionProvider
    observed_at: datetime
    valid_minutes: int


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


def build_snapshot(
    account: SubscriptionAccount,
    node: str,
    capture: str,
    observed_at: datetime,
    valid_for: timedelta,
) -> SubscriptionBalance:
    if account.provider == "codex":
        result = object_of(json.loads, capture)
        if not is_object_dict(result):
            raise UsageProbeError("Codex quota read returned an invalid result")
        primary = parse_codex_primary_window(result)
        secondary = parse_codex_secondary_window(result)
        windows = (_window(primary, "default", "primary"),)
        if secondary is not None:
            windows += (_window(secondary, "default", "secondary"),)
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
    _ = parser.add_argument("--owner-home", type=Path, required=True)
    _ = parser.add_argument("--node", required=True)
    _ = parser.add_argument("--account", required=True)
    _ = parser.add_argument("--provider", choices=("codex", "claude", "antigravity"), required=True)
    _ = parser.add_argument("--observed-at", type=datetime.fromisoformat, required=True)
    _ = parser.add_argument("--valid-minutes", type=int, default=30)
    args = parser.parse_args(namespace=_Arguments())
    try:
        account = SubscriptionAccount(account=args.account, provider=args.provider)
        publish_snapshot(
            args.owner_home,
            account,
            args.node,
            sys.stdin.buffer.read(_MAX_CAPTURE + 1),
            args.observed_at,
            args.valid_minutes,
        )
    except (OSError, ValueError, UsageProbeError):
        _ = sys.stderr.write("Unable to publish the subscription reading.\n")
        return 1
    return 0


def publish_snapshot(
    home: Path,
    account: SubscriptionAccount,
    node: str,
    capture: bytes,
    observed_at: datetime,
    valid_minutes: int,
) -> None:
    if not home.is_absolute() or home.resolve(strict=True) != home:
        raise ValueError("Invalid Owner home")
    if not 1 <= valid_minutes <= 1440:
        raise ValueError("Invalid subscription freshness period")
    if len(capture) > _MAX_CAPTURE:
        raise ValueError("Subscription capture is too large")
    result = build_snapshot(
        account, node, capture.decode(), observed_at, timedelta(minutes=valid_minutes)
    )
    destination = home / "subscription-balances" / f"{account.provider}-{account.account}.json"
    write_private_bytes(destination, result.model_dump_json().encode())


if __name__ == "__main__":
    raise SystemExit(main())
