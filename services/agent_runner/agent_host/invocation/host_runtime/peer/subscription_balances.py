# meiva:link services/agent_runner/agent_host/invocation/docs/subscription-balances.md

import asyncio
import contextlib
import json
import os
import selectors
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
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
_CODEX_FRESHNESS = timedelta(minutes=30)
_AGY_REFRESH_AGE = timedelta(minutes=5)
_AGY_FAILURE_COOLDOWN = timedelta(seconds=60)
ANTIGRAVITY_CLI_TIMEOUT_S = 15.0
_CODEX_RPC_TIMEOUT_S = 10.0
_DEFAULT_PROBE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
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


class _ProbeCache:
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
    codex: tuple[Path, Path] | None = None
    claude: Path | None = None
    environ: Mapping[str, str] = field(default_factory=dict[str, str])
    on_persist: Callable[[SubscriptionBalance], None] | None = None
    _agy_cache: _ProbeCache = field(
        default_factory=_ProbeCache, init=False, repr=False, compare=False
    )
    _codex_cache: _ProbeCache = field(
        default_factory=_ProbeCache, init=False, repr=False, compare=False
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
        rows: list[SubscriptionBalance] = []
        for account in self.accounts:
            if account.provider == "antigravity" and self.antigravity is not None:
                rows.append(self._read_antigravity(account, now))
            elif account.provider == "codex" and self.codex is not None:
                rows.append(self._read_codex(account, now))
            else:
                rows.append(self._read(account, now))
        for provider in ("antigravity", "codex", "claude"):
            synthetic_account = self._synthetic_account(provider)
            if synthetic_account is None:
                continue
            if provider == "antigravity":
                synthetic = self._read_antigravity(synthetic_account, now)
            elif provider == "codex":
                synthetic = self._read_codex(synthetic_account, now)
            else:
                synthetic = self._read(synthetic_account, now)
            if synthetic.windows and synthetic.observed_at is not None:
                rows.append(synthetic)
        return tuple(rows)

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
        self._agy_cache.wake.clear()
        updated = False
        for account in self._antigravity_targets():
            now = self.clock()
            if _is_recent(self._cached_reading(self._agy_cache, account, now), now):
                continue
            if self._probe_and_store_antigravity(account, now):
                updated = True
        return updated

    def refresh_codex_once(self) -> bool:
        if self.codex is None:
            return False
        self._codex_cache.wake.clear()
        _, provider_home = self.codex
        if not (provider_home / "auth.json").is_file():
            return False
        updated = False
        for account in self._codex_targets():
            now = self.clock()
            if _is_recent(self._cached_reading(self._codex_cache, account, now), now):
                continue
            if self._probe_and_store_codex(account, now):
                updated = True
        return updated

    async def refresh_loop(self, stop: asyncio.Event) -> None:
        if self.antigravity is None and self.codex is None:
            return
        while not stop.is_set():
            if self.antigravity is not None:
                _ = await asyncio.to_thread(self.refresh_antigravity_once)
            if self.codex is not None:
                _ = await asyncio.to_thread(self.refresh_codex_once)
            interval_s = self._next_refresh_delay_s(self.clock())
            if not await self._wait_refresh_interval(stop, interval_s):
                return

    def _next_refresh_delay_s(self, now: datetime) -> float:
        delay = _AGY_REFRESH_AGE.total_seconds()
        for cache in (self._agy_cache, self._codex_cache):
            with cache.lock:
                failed = cache.last_failure
            if failed is not None and failed <= now:
                remaining = (_AGY_FAILURE_COOLDOWN - (now - failed)).total_seconds()
                delay = min(delay, max(1.0, remaining))
        return delay

    async def _wait_refresh_interval(self, stop: asyncio.Event, interval_s: float) -> bool:
        deadline = asyncio.get_running_loop().time() + interval_s
        while not stop.is_set():
            if self._agy_cache.wake.is_set() or self._codex_cache.wake.is_set():
                return True
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return True
            try:
                _ = await asyncio.wait_for(stop.wait(), timeout=min(remaining, 0.5))
            except TimeoutError:
                continue
        return False

    def _cached_reading(
        self, cache: _ProbeCache, account: SubscriptionAccount, now: datetime
    ) -> SubscriptionBalance:
        disk = self._read(account, now)
        with cache.lock:
            mem = cache.readings.get(account.account)
        if mem is None or (mem.observed_at is not None and mem.observed_at > now):
            return disk
        if disk.observed_at is None or (
            mem.observed_at is not None and mem.observed_at >= disk.observed_at
        ):
            return mem
        return disk

    def _cached_antigravity(
        self, account: SubscriptionAccount, now: datetime
    ) -> SubscriptionBalance:
        return self._cached_reading(self._agy_cache, account, now)

    def _read_antigravity(self, account: SubscriptionAccount, now: datetime) -> SubscriptionBalance:
        cached = self._cached_reading(self._agy_cache, account, now)
        if not _is_recent(cached, now):
            self._agy_cache.wake.set()
        return cached

    def _read_codex(self, account: SubscriptionAccount, now: datetime) -> SubscriptionBalance:
        cached = self._cached_reading(self._codex_cache, account, now)
        if not _is_recent(cached, now):
            self._codex_cache.wake.set()
        return cached

    def _persist_reading(self, reading: SubscriptionBalance, label: str) -> None:
        path = self.home / "subscription-balances" / f"{reading.provider}-{reading.account}.json"
        try:
            write_private_bytes(path, reading.model_dump_json().encode())
        except OSError:
            logger.warning("Unable to persist an observed {} subscription window", label)
        if self.on_persist is not None:
            try:
                self.on_persist(reading)
            except Exception:
                logger.warning("Unable to store {} subscription window in host_db", label)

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
            self._persist_reading(reading, "Antigravity")
            with self._agy_cache.lock:
                self._agy_cache.last_failure = None
                self._agy_cache.readings[account.account] = reading
            return True
        finally:
            with self._agy_cache.lock:
                self._agy_cache.refreshing = False

    def _probe_and_store_codex(self, account: SubscriptionAccount, now: datetime) -> bool:
        with self._codex_cache.lock:
            if self._codex_cache.refreshing:
                return False
            failed = self._codex_cache.last_failure
            if failed is not None and failed <= now and now - failed < _AGY_FAILURE_COOLDOWN:
                return False
            self._codex_cache.refreshing = True
        try:
            windows = self._probe_codex_rpc(now)
            finished = self.clock()
            if not windows:
                with self._codex_cache.lock:
                    self._codex_cache.last_failure = finished
                return False
            reading = SubscriptionBalance(
                node=self.node,
                provider="codex",
                account=account.account,
                observed_at=finished,
                expires_at=finished + _CODEX_FRESHNESS,
                windows=windows,
            )
            self._persist_reading(reading, "Codex")
            with self._codex_cache.lock:
                self._codex_cache.last_failure = None
                self._codex_cache.readings[account.account] = reading
            return True
        finally:
            with self._codex_cache.lock:
                self._codex_cache.refreshing = False

    def _probe_path(self, executable: Path) -> str:
        raw_path = self.environ.get("PATH") or _DEFAULT_PROBE_PATH
        exe_dir = str(executable.parent)
        parts = raw_path.split(os.pathsep)
        return raw_path if exe_dir in parts else f"{exe_dir}{os.pathsep}{raw_path}"

    def _probe_antigravity_cli(self, now: datetime) -> tuple[SubscriptionWindow, ...]:
        if self.antigravity is None:
            return ()
        executable, provider_home = self.antigravity
        env: dict[str, str] = {
            "HOME": str(provider_home),
            "PATH": self._probe_path(executable),
        }
        for key in ("TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"):
            if value := self.environ.get(key):
                env[key] = value
        try:
            proc = subprocess.run(  # noqa: S603 - configured local Antigravity binary with fixed /usage argv
                [str(executable), "-p", "/usage", "--output-format", "json", "--mode", "plan"],
                capture_output=True,
                text=True,
                timeout=ANTIGRAVITY_CLI_TIMEOUT_S,
                check=False,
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
        executable, provider_home = self.codex
        if not (provider_home / "auth.json").is_file():
            return ()
        result = _query_codex_rate_limits(
            executable=executable,
            host_home=self.home,
            codex_home=provider_home,
            timeout_s=_CODEX_RPC_TIMEOUT_S,
            path_env=self._probe_path(executable),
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
        self._persist_reading(reading, "Claude")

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
    host_home: Path,
    codex_home: Path,
    timeout_s: float,
    path_env: str = _DEFAULT_PROBE_PATH,
) -> Mapping[str, object] | None:
    env = {
        "HOME": str(host_home),
        "CODEX_HOME": str(codex_home),
        "PATH": path_env,
        "LANG": "C",
        "LC_ALL": "C",
    }
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(  # noqa: S603 - configured local Codex binary with fixed app-server argv
            [str(executable), "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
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
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.kill()
                _ = proc.wait(timeout=2.0)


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
