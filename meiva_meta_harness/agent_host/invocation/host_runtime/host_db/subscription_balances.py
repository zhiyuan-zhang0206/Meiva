# meiva:link meiva_meta_harness/agent_host/invocation/docs/subscription-balances.md

import asyncio
import contextlib
import json
import os
import selectors
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Literal

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.status import (
    SubscriptionAccount,
    SubscriptionBalance,
    SubscriptionWindow,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.lifecycle import run_bounded, spawn, stop
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, probe_environment
from base.log import logger
from meiva_meta_harness.harness import RateLimitObserved
from meiva_meta_harness.harness.antigravity import antigravity_usage_command

_CLAUDE_FRESHNESS = timedelta(minutes=30)
_AGY_FRESHNESS = timedelta(minutes=30)
_CODEX_FRESHNESS = timedelta(minutes=30)
_AGY_REFRESH_AGE = timedelta(minutes=5)
_AGY_FAILURE_COOLDOWN = timedelta(seconds=60)
ANTIGRAVITY_CLI_TIMEOUT_S = 15.0
_CODEX_RPC_TIMEOUT_S = 10.0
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


class _ProbeState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_failure: datetime | None = None
        self.refreshing: bool = False
        self.wake = threading.Event()


@dataclass(frozen=True, slots=True)
class LocalSubscriptionBalances:
    node: str
    accounts: tuple[SubscriptionAccount, ...]
    clock: Callable[[], datetime]
    read_stored: Callable[[], tuple[SubscriptionBalance, ...]]
    persist: Callable[[SubscriptionBalance], bool]
    antigravity: tuple[Path, Path] | None = None
    codex: tuple[Path, Path] | None = None
    claude: Path | None = None
    environ: Mapping[str, str] = field(default_factory=dict[str, str])
    _claude_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )
    _agy_probe: _ProbeState = field(
        default_factory=_ProbeState, init=False, repr=False, compare=False
    )
    _codex_probe: _ProbeState = field(
        default_factory=_ProbeState, init=False, repr=False, compare=False
    )

    def _synthetic_account(
        self, provider: Literal["antigravity", "codex", "claude"]
    ) -> SubscriptionAccount | None:
        if any(account.provider == provider for account in self.accounts):
            return None
        enabled = (
            self.antigravity is not None
            if provider == "antigravity"
            else (self.codex is not None if provider == "codex" else self.claude is not None)
        )
        return SubscriptionAccount(provider=provider, account=provider) if enabled else None

    def read(self) -> tuple[SubscriptionBalance, ...]:
        now = self.clock()
        stored = self._observed(now)
        rows = list(stored.values())
        rows.extend(
            SubscriptionBalance(node=self.node, provider=account.provider, account=account.account)
            for account in self.accounts
            if (account.provider, account.account) not in stored
        )
        for account in self._antigravity_targets():
            if not _is_recent(self._reading(account, stored), now):
                self._agy_probe.wake.set()
        for account in self._codex_targets():
            if not _is_recent(self._reading(account, stored), now):
                self._codex_probe.wake.set()
        return tuple(rows)

    def _observed(self, now: datetime) -> dict[tuple[str, str], SubscriptionBalance]:
        return {
            (row.provider, row.account): row
            for row in self.read_stored()
            if row.observed_at is not None and row.observed_at <= now
        }

    def _reading(
        self, account: SubscriptionAccount, stored: Mapping[tuple[str, str], SubscriptionBalance]
    ) -> SubscriptionBalance:
        return stored.get((account.provider, account.account)) or SubscriptionBalance(
            node=self.node, provider=account.provider, account=account.account
        )

    def _antigravity_targets(self) -> list[SubscriptionAccount]:
        explicit = [account for account in self.accounts if account.provider == "antigravity"]
        if explicit:
            return explicit
        synthetic = self._synthetic_account("antigravity")
        return [synthetic] if synthetic is not None else []

    def _codex_targets(self) -> list[SubscriptionAccount]:
        explicit = [account for account in self.accounts if account.provider == "codex"]
        if explicit:
            return explicit
        synthetic = self._synthetic_account("codex")
        return [synthetic] if synthetic is not None else []

    def refresh_antigravity_once(self) -> bool:
        if self.antigravity is None:
            return False
        self._agy_probe.wake.clear()
        stored = self._observed(self.clock())
        updated = False
        for account in self._antigravity_targets():
            now = self.clock()
            if _is_recent(self._reading(account, stored), now):
                continue
            if self._probe_and_store_antigravity(account, now):
                updated = True
        return updated

    def refresh_codex_once(self) -> bool:
        if self.codex is None:
            return False
        self._codex_probe.wake.clear()
        stored = self._observed(self.clock())
        updated = False
        for account in self._codex_targets():
            now = self.clock()
            if _is_recent(self._reading(account, stored), now):
                continue
            if self._probe_and_store_codex(account, now):
                updated = True
        return updated

    async def refresh_loop(self, stop: asyncio.Event) -> None:
        if self.antigravity is None and self.codex is None:
            return
        while not stop.is_set():
            try:
                _ = await asyncio.to_thread(self.refresh_antigravity_once)
                _ = await asyncio.to_thread(self.refresh_codex_once)
            except (OSError, SQLiteError) as error:
                logger.warning("Unable to read subscription balances ({})", type(error).__name__)
            interval_s = self._next_refresh_delay_s(self.clock())
            if not await self._wait_refresh_interval(stop, interval_s):
                return

    def _next_refresh_delay_s(self, now: datetime) -> float:
        delay = _AGY_REFRESH_AGE.total_seconds()
        for cache in (self._agy_probe, self._codex_probe):
            with cache.lock:
                failed = cache.last_failure
            if failed is not None and failed <= now:
                remaining = (_AGY_FAILURE_COOLDOWN - (now - failed)).total_seconds()
                delay = min(delay, max(1.0, remaining))
        return delay

    async def _wait_refresh_interval(self, stop: asyncio.Event, interval_s: float) -> bool:
        deadline = asyncio.get_running_loop().time() + interval_s
        while not stop.is_set():
            if self._agy_probe.wake.is_set() or self._codex_probe.wake.is_set():
                return True
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return True
            try:
                _ = await asyncio.wait_for(stop.wait(), timeout=min(remaining, 0.5))
            except TimeoutError:
                continue
        return False

    def _probe_and_store_antigravity(self, account: SubscriptionAccount, now: datetime) -> bool:
        with self._agy_probe.lock:
            if self._agy_probe.refreshing:
                return False
            failed = self._agy_probe.last_failure
            if failed is not None and failed <= now and now - failed < _AGY_FAILURE_COOLDOWN:
                return False
            self._agy_probe.refreshing = True
        try:
            windows = self._probe_antigravity_cli(now)
            finished = self.clock()
            if not windows:
                with self._agy_probe.lock:
                    self._agy_probe.last_failure = finished
                return False
            reading = SubscriptionBalance(
                node=self.node,
                provider="antigravity",
                account=account.account,
                observed_at=finished,
                expires_at=finished + _AGY_FRESHNESS,
                windows=windows,
            )
            persisted = self.persist(reading)
            with self._agy_probe.lock:
                self._agy_probe.last_failure = None if persisted else finished
            return persisted
        finally:
            with self._agy_probe.lock:
                self._agy_probe.refreshing = False

    def _probe_and_store_codex(self, account: SubscriptionAccount, now: datetime) -> bool:
        with self._codex_probe.lock:
            if self._codex_probe.refreshing:
                return False
            failed = self._codex_probe.last_failure
            if failed is not None and failed <= now and now - failed < _AGY_FAILURE_COOLDOWN:
                return False
            self._codex_probe.refreshing = True
        try:
            windows = self._probe_codex_rpc(now)
            finished = self.clock()
            if not windows:
                with self._codex_probe.lock:
                    self._codex_probe.last_failure = finished
                return False
            reading = SubscriptionBalance(
                node=self.node,
                provider="codex",
                account=account.account,
                observed_at=finished,
                expires_at=finished + _CODEX_FRESHNESS,
                windows=windows,
            )
            persisted = self.persist(reading)
            with self._codex_probe.lock:
                self._codex_probe.last_failure = None if persisted else finished
            return persisted
        finally:
            with self._codex_probe.lock:
                self._codex_probe.refreshing = False

    def _probe_environment(self, harness: Harness, user_home: Path) -> dict[str, str]:
        return probe_environment(
            harness.value,
            environ=self.environ,
            homes=ProcessHomes.from_environment(self.environ, user_home=user_home),
        )

    def _probe_antigravity_cli(self, now: datetime) -> tuple[SubscriptionWindow, ...]:
        if self.antigravity is None:
            return ()
        executable, user_home = self.antigravity
        env = self._probe_environment(Harness.ANTIGRAVITY, user_home)
        try:
            proc = run_bounded(
                ProcessKind.EXTERNAL_PROBE,
                antigravity_usage_command(executable),
                ANTIGRAVITY_CLI_TIMEOUT_S,
                harness=Harness.ANTIGRAVITY.value,
                capture_output=True,
                text=True,
                env=env,
            )
        except subprocess.TimeoutExpired:
            logger.warning(
                "Antigravity balance probe timed out after {:.1f}s", ANTIGRAVITY_CLI_TIMEOUT_S
            )
            return ()
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Antigravity balance probe failed ({})", type(exc).__name__)
            return ()
        if proc.returncode != 0:
            lines = proc.stderr.strip().splitlines() if proc.stderr else []
            detail = lines[-1][:200] if lines else ""
            if detail:
                logger.warning(
                    "Antigravity balance probe exited with status {}: {}",
                    proc.returncode,
                    detail,
                )
            else:
                logger.warning("Antigravity balance probe exited with status {}", proc.returncode)
            return ()
        windows = parse_antigravity_usage_json(proc.stdout, now)
        if not windows:
            logger.warning("Antigravity balance probe returned no usable quota windows")
        return windows

    def _probe_codex_rpc(self, now: datetime) -> tuple[SubscriptionWindow, ...]:
        if self.codex is None:
            return ()
        executable, user_home = self.codex
        result = _query_codex_rate_limits(
            executable=executable,
            timeout_s=_CODEX_RPC_TIMEOUT_S,
            env=self._probe_environment(Harness.CODEX, user_home),
        )
        if result is None:
            logger.warning("Codex balance probe failed or returned no rate limits")
            return ()
        return parse_codex_rate_limits_json(result, now)

    async def observe_claude(self, account: SubscriptionAccount, event: RateLimitObserved) -> None:
        if account.provider != "claude":
            return
        synthetic = self._synthetic_account("claude")
        if account not in self.accounts and account != synthetic:
            return
        try:
            await asyncio.to_thread(self._observe_claude, account, event)
        except (OSError, SQLiteError, ValueError, OverflowError):
            logger.warning("Unable to record an observed Claude subscription window")

    def _observe_claude(self, account: SubscriptionAccount, event: RateLimitObserved) -> None:
        with self._claude_lock:
            self._write_claude(account, event, self.clock())

    def _write_claude(
        self, account: SubscriptionAccount, event: RateLimitObserved, now: datetime
    ) -> None:
        window = _claude_window(event, now)
        if window is None:
            return
        prior = self._reading(account, self._observed(now))
        other_windows = tuple(
            old
            for old in prior.windows
            if old.name != window.name and (old.resets_at is None or old.resets_at > now)
        )
        observed_at = now
        expires_at = now + _CLAUDE_FRESHNESS
        windows = (window,)
        if (
            other_windows
            and prior.observed_at is not None
            and prior.expires_at is not None
            and prior.expires_at > now
        ):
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
        _ = self.persist(reading)


def _read_rpc_json(
    proc: subprocess.Popen[bytes],
    selector: selectors.BaseSelector,
    deadline: float,
    pending: list[bytes],
) -> Mapping[str, object] | None:
    while True:
        buf = pending[0]
        if b"\n" in buf:
            line_bytes, rest = buf.split(b"\n", 1)
            pending[0] = rest
            line = line_bytes.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                parsed = object_of(json.loads, line)
            except ValueError:
                continue
            if is_object_dict(parsed):
                return parsed
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not selector.select(timeout=max(0.0, remaining)):
            return None
        if proc.stdout is None:
            return None
        chunk = os.read(proc.stdout.fileno(), 4096)
        if not chunk:
            return None
        pending[0] = buf + chunk


def _query_codex_rate_limits(
    *,
    executable: Path,
    timeout_s: float,
    env: Mapping[str, str],
) -> Mapping[str, object] | None:
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = spawn(
            ProcessKind.EXTERNAL_PROBE,
            [str(executable), "app-server"],
            harness=Harness.CODEX.value,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        if proc.stdin is None or proc.stdout is None:
            return None
        deadline = time.monotonic() + timeout_s
        pending = [b""]
        with selectors.DefaultSelector() as selector:
            _ = selector.register(proc.stdout, selectors.EVENT_READ)
            init_req = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "meiva-host-status", "version": "1.0"}},
                }
            )
            _ = proc.stdin.write((init_req + "\n").encode("utf-8"))
            proc.stdin.flush()
            while True:
                msg = _read_rpc_json(proc, selector, deadline, pending)
                if msg is None:
                    return None
                if msg.get("id") == 1:
                    if "error" in msg:
                        return None
                    break
            read_req = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "account/rateLimits/read",
                    "params": None,
                }
            )
            _ = proc.stdin.write((read_req + "\n").encode("utf-8"))
            proc.stdin.flush()
            while True:
                msg = _read_rpc_json(proc, selector, deadline, pending)
                if msg is None:
                    return None
                if msg.get("id") == 2:
                    result = msg.get("result")
                    return result if is_object_dict(result) else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if proc is not None:
            _close_codex_probe(proc)


def _close_codex_probe(proc: subprocess.Popen[bytes]) -> None:
    if proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()
    try:
        _ = stop(ProcessKind.EXTERNAL_PROBE, proc, harness=Harness.CODEX.value)
    finally:
        if proc.stdout is not None:
            proc.stdout.close()


def parse_codex_rate_limits_json(
    payload: Mapping[str, object], now: datetime
) -> tuple[SubscriptionWindow, ...]:
    limits: Mapping[str, object] | None = None
    by_id = payload.get("rateLimitsByLimitId")
    if is_object_dict(by_id) and is_object_dict(codex_limits := by_id.get("codex")):
        limits = codex_limits
    elif is_object_dict(direct := payload.get("rateLimits")) and direct.get("limitId") in (
        None,
        "codex",
    ):
        limits = direct
    if limits is None:
        return ()
    windows: list[SubscriptionWindow] = []
    for slot in ("primary", "secondary"):
        raw_win = limits.get(slot)
        if not is_object_dict(raw_win):
            continue
        used = raw_win.get("usedPercent")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 100:
            continue
        mins = raw_win.get("windowDurationMins")
        duration = None
        if not isinstance(mins, bool) and isinstance(mins, int) and mins >= 1:
            duration = mins
        resets_at = _parse_codex_reset(raw_win.get("resetsAt"), now)
        windows.append(
            SubscriptionWindow(
                group="default",
                name=slot,
                remaining_percent=float(100 - used),
                duration_minutes=duration,
                resets_at=resets_at,
            )
        )
    return tuple(windows)


def _parse_codex_reset(raw: object, now: datetime) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        parsed = datetime.fromtimestamp(float(raw), tz=UTC)
        return None if parsed <= now else parsed
    return _parse_reset(raw, now)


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
        and all(window.resets_at is None or window.resets_at > now for window in reading.windows)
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
