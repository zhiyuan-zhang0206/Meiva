# meiva:link meiva_builtins/plugins/meiva_usage/README.md

import asyncio
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance, SubscriptionWindow
from base.host.private_storage import write_private_bytes
from base.lm.harness import RateLimitObserved
from base.log import logger

_MAX_RECEIPT_BYTES = 4096
_CLAUDE_FRESHNESS = timedelta(minutes=30)
_CLAUDE_WINDOWS: dict[str, tuple[Literal["session", "weekly"], int]] = {
    "five_hour": ("session", 300),
    "seven_day": ("weekly", 10080),
}


@dataclass(frozen=True, slots=True)
class LocalSubscriptionBalances:
    home: Path
    node: str
    uid: int
    accounts: tuple[SubscriptionAccount, ...]
    clock: Callable[[], datetime]

    def read(self) -> tuple[SubscriptionBalance, ...]:
        now = self.clock()
        return tuple(self._read(account, now) for account in self.accounts)

    async def observe_claude(self, account: SubscriptionAccount, event: RateLimitObserved) -> None:
        if account.provider != "claude" or account not in self.accounts:
            return
        try:
            await asyncio.to_thread(self._write_claude, account, event, self.clock())
        except (OSError, ValueError, OverflowError):
            logger.warning("Unable to record an observed Claude subscription window")

    def _write_claude(
        self, account: SubscriptionAccount, event: RateLimitObserved, now: datetime
    ) -> None:
        window = _claude_window(event, now)
        if window is None:
            return
        prior = self._read(account, now)
        other_windows = tuple(
            old
            for old in prior.windows
            if old.name != window.name and (old.resets_at is None or old.resets_at > now)
        )
        observed_at = now
        expires_at = now + _CLAUDE_FRESHNESS
        windows = (window,)
        if other_windows and prior.expires_at is not None and prior.expires_at > now:
            observed_at = prior.observed_at
            expires_at = min(prior.expires_at, expires_at)
            windows = tuple(sorted((*other_windows, window), key=lambda current: current.name))
        reading = SubscriptionBalance(
            node=self.node,
            provider="claude",
            account=account.account,
            observed_at=observed_at,
            expires_at=expires_at,
            windows=windows,
        )
        path = self.home / "subscription-balances" / f"claude-{account.account}.json"
        write_private_bytes(path, reading.model_dump_json().encode())

    def _read(self, account: SubscriptionAccount, now: datetime) -> SubscriptionBalance:
        try:
            return self._load(account, now)
        except (OSError, ValueError):
            return SubscriptionBalance(
                node=self.node, provider=account.provider, account=account.account
            )

    def _load(self, account: SubscriptionAccount, now: datetime) -> SubscriptionBalance:
        directory = self.home / "subscription-balances"
        path = directory / f"{account.provider}-{account.account}.json"
        parent = directory.lstat()
        if parent.st_uid != self.uid or parent.st_mode != stat.S_IFDIR | 0o700:
            raise ValueError("Subscription balances directory is not private")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            attrs = os.fstat(stream.fileno())
            if (
                attrs.st_uid != self.uid
                or attrs.st_mode != stat.S_IFREG | 0o600
                or attrs.st_nlink != 1
            ):
                raise ValueError("Subscription balance receipt is not private")
            raw = stream.read(_MAX_RECEIPT_BYTES + 1)
        if len(raw) > _MAX_RECEIPT_BYTES:
            raise ValueError("Subscription balance receipt is too large")
        result = SubscriptionBalance.model_validate_json(raw)
        if (
            (result.node, result.provider, result.account)
            != (self.node, account.provider, account.account)
            or result.observed_at is None
            or result.observed_at > now
        ):
            raise ValueError("Subscription balance receipt is outside its configured scope")
        return result


def _claude_window(event: RateLimitObserved, now: datetime) -> SubscriptionWindow | None:
    slot = _CLAUDE_WINDOWS.get(event.rate_limit_type or "")
    utilization = event.utilization
    if slot is None or utilization is None or not 0 <= utilization <= 1:
        return None
    reset = None if event.resets_at is None else datetime.fromtimestamp(event.resets_at, tz=UTC)
    if reset is not None and reset <= now:
        return None
    name, minutes = slot
    return SubscriptionWindow(
        name=name,
        duration_minutes=minutes,
        remaining_percent=(1 - utilization) * 100,
        resets_at=reset,
    )
