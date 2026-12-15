# meiva:link meiva_builtins/plugins/meiva_usage/README.md

import asyncio
import json
import os
import stat
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance, SubscriptionWindow
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.private_storage import write_private_bytes
from base.lm.harness import RateLimitObserved
from base.log import logger

_MAX_RECEIPT_BYTES = 4096
_CLAUDE_FRESHNESS = timedelta(minutes=30)
_AGY_FRESHNESS = timedelta(minutes=30)
_AGY_REFRESH_AGE = timedelta(minutes=5)
_AGY_FAILURE_COOLDOWN = timedelta(seconds=60)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_CLAUDE_WINDOWS: dict[str, tuple[Literal["session", "weekly"], int]] = {
    "five_hour": ("session", 300),
    "seven_day": ("weekly", 10080),
}
_AGY_GROUPS: dict[str, Literal["gemini", "claude_gpt"]] = {
    "gemini models": "gemini",
    "claude and gpt models": "claude_gpt",
}
_AGY_WINDOWS: dict[str, tuple[Literal["session", "weekly"], int]] = {
    "5h": ("session", 300),
    "weekly": ("weekly", 10080),
}


class _AntigravityProbeCache:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_failure: datetime | None = None
        self.refreshing: bool = False
        self.readings: dict[str, SubscriptionBalance] = {}
        self.wake = threading.Event()


@dataclass(frozen=True, slots=True)
class LocalSubscriptionBalances:
    home: Path
    node: str
    uid: int
    accounts: tuple[SubscriptionAccount, ...]
    clock: Callable[[], datetime]
    antigravity: tuple[Path, Path] | None = None
    _agy_cache: _AntigravityProbeCache = field(
        default_factory=_AntigravityProbeCache, init=False, repr=False, compare=False
    )

    def read(self) -> tuple[SubscriptionBalance, ...]:
        now = self.clock()
        rows = [
            self._read_antigravity(account, now)
            if account.provider == "antigravity" and self.antigravity is not None
            else self._read(account, now)
            for account in self.accounts
        ]
        if self.antigravity is not None and not any(
            account.provider == "antigravity" for account in self.accounts
        ):
            synthetic = self._read_antigravity(
                SubscriptionAccount(provider="antigravity", account="antigravity"), now
            )
            if (
                synthetic.windows
                and synthetic.expires_at is not None
                and synthetic.expires_at > now
            ):
                rows.append(synthetic)
        return tuple(rows)

    def _antigravity_targets(self) -> list[SubscriptionAccount]:
        return [account for account in self.accounts if account.provider == "antigravity"] or [
            SubscriptionAccount(provider="antigravity", account="antigravity")
        ]

    def refresh_antigravity_once(self) -> bool:
        if self.antigravity is None:
            return False
        self._agy_cache.wake.clear()
        updated = False
        for account in self._antigravity_targets():
            now = self.clock()
            if _is_recent(self._cached_antigravity(account, now), now):
                continue
            if self._probe_and_store_antigravity(account, now):
                updated = True
        return updated

    async def refresh_loop(self, stop: asyncio.Event) -> None:
        if self.antigravity is None:
            return
        interval_s = _AGY_REFRESH_AGE.total_seconds()
        while not stop.is_set():
            _ = await asyncio.to_thread(self.refresh_antigravity_once)
            if not await self._wait_refresh_interval(stop, interval_s):
                return

    async def _wait_refresh_interval(self, stop: asyncio.Event, interval_s: float) -> bool:
        deadline = asyncio.get_running_loop().time() + interval_s
        while not stop.is_set():
            if self._agy_cache.wake.is_set():
                return True
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return True
            try:
                _ = await asyncio.wait_for(stop.wait(), timeout=min(remaining, 0.5))
            except TimeoutError:
                continue
        return False

    def _cached_antigravity(
        self, account: SubscriptionAccount, now: datetime
    ) -> SubscriptionBalance:
        disk = self._read(account, now)
        with self._agy_cache.lock:
            mem = self._agy_cache.readings.get(account.account)
        if mem is None or (mem.observed_at is not None and mem.observed_at > now):
            return disk
        if disk.observed_at is None or (
            mem.observed_at is not None and mem.observed_at >= disk.observed_at
        ):
            return mem
        return disk

    def _read_antigravity(self, account: SubscriptionAccount, now: datetime) -> SubscriptionBalance:
        cached = self._cached_antigravity(account, now)
        if not _is_recent(cached, now):
            self._agy_cache.wake.set()
        return cached

    def _probe_and_store_antigravity(self, account: SubscriptionAccount, now: datetime) -> bool:
        with self._agy_cache.lock:
            if self._agy_cache.refreshing:
                return False
            failed = self._agy_cache.last_failure
            if failed is not None and failed <= now and now - failed < _AGY_FAILURE_COOLDOWN:
                return False
            self._agy_cache.refreshing = True
        try:
            windows = self._probe_antigravity_cli(now)
            finished = self.clock()
            if not windows:
                with self._agy_cache.lock:
                    self._agy_cache.last_failure = finished
                return False
            reading = SubscriptionBalance(
                node=self.node,
                provider="antigravity",
                account=account.account,
                observed_at=finished,
                expires_at=finished + _AGY_FRESHNESS,
                windows=windows,
            )
            path = self.home / "subscription-balances" / f"antigravity-{account.account}.json"
            try:
                write_private_bytes(path, reading.model_dump_json().encode())
            except OSError:
                logger.warning("Unable to persist an observed Antigravity subscription window")
            with self._agy_cache.lock:
                self._agy_cache.last_failure = None
                self._agy_cache.readings[account.account] = reading
            return True
        finally:
            with self._agy_cache.lock:
                self._agy_cache.refreshing = False

    def _probe_antigravity_cli(self, now: datetime) -> tuple[SubscriptionWindow, ...]:
        if self.antigravity is None:
            return ()
        executable, provider_home = self.antigravity
        try:
            proc = subprocess.run(  # noqa: S603 - configured local Antigravity binary with fixed /usage argv
                [str(executable), "-p", "/usage", "--output-format", "json", "--mode", "plan"],
                capture_output=True,
                text=True,
                timeout=4.0,
                check=False,
                env={
                    "HOME": str(provider_home),
                    "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                },
            )
        except (OSError, subprocess.SubprocessError):
            return ()
        if proc.returncode != 0:
            return ()
        return parse_antigravity_usage_json(proc.stdout, now)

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


def _is_recent(reading: SubscriptionBalance, now: datetime) -> bool:
    return (
        bool(reading.windows)
        and reading.observed_at is not None
        and reading.expires_at is not None
        and reading.expires_at > now
        and now - reading.observed_at < _AGY_REFRESH_AGE
    )


def _extract_agy_groups(payload: object) -> list[object]:
    if not is_object_dict(payload) or payload.get("status") != "SUCCESS":
        return []
    command = payload.get("command")
    if (
        payload.get("num_turns", 0) != 0
        or not is_object_dict(command)
        or command.get("name") != "usage"
    ):
        return []
    data = command.get("data")
    groups = data.get("groups") if is_object_dict(data) else None
    return groups if is_object_list(groups) else []


def _parse_agy_group(entry: object, now: datetime) -> list[SubscriptionWindow]:
    if not is_object_dict(entry):
        return []
    raw_name = entry.get("name")
    group = _AGY_GROUPS.get(raw_name.strip().lower()) if isinstance(raw_name, str) else None
    buckets = entry.get("buckets")
    if group is None or not is_object_list(buckets):
        return []
    return [w for b in buckets if (w := _parse_agy_bucket(b, group, now)) is not None]


def parse_antigravity_usage_json(raw: str, now: datetime) -> tuple[SubscriptionWindow, ...]:
    try:
        payload = object_of(json.loads, raw)
    except ValueError:
        return ()
    windows: list[SubscriptionWindow] = []
    seen: set[tuple[str, str]] = set()
    for entry in _extract_agy_groups(payload):
        for parsed in _parse_agy_group(entry, now):
            if (parsed.group, parsed.name) not in seen:
                seen.add((parsed.group, parsed.name))
                windows.append(parsed)
    return tuple(windows)


def _parse_agy_bucket(
    bucket: object, group: Literal["gemini", "claude_gpt"], now: datetime
) -> SubscriptionWindow | None:
    if not is_object_dict(bucket) or bucket.get("disabled") is True:
        return None
    slot = _AGY_WINDOWS.get(str(bucket.get("window") or ""))
    fraction = bucket.get("remaining_fraction")
    if (
        slot is None
        or isinstance(fraction, bool)
        or not isinstance(fraction, (int, float))
        or not 0 <= fraction <= 1
    ):
        return None
    reset = _parse_reset(bucket.get("reset_time"), now)
    name, minutes = slot
    return SubscriptionWindow(
        group=group,
        name=name,
        remaining_percent=float(fraction) * 100,
        duration_minutes=minutes,
        resets_at=reset,
    )


def _parse_reset(raw: object, now: datetime) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    parsed = parsed.astimezone(UTC)
    if parsed == _EPOCH or parsed <= now:
        return None
    return parsed
