# meiva:link meiva_builtins/plugins/meiva_usage/README.md

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance

_MAX_RECEIPT_BYTES = 4096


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
