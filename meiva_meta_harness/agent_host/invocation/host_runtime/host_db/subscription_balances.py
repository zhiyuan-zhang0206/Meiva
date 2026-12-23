# meiva:link meiva_meta_harness/agent_host/invocation/docs/subscription-balances.md

import asyncio
import binascii
import json
import os
import re
import subprocess
import threading
from base64 import urlsafe_b64decode
from collections.abc import Awaitable, Callable, Generator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import Literal

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.status import (
    SUBSCRIPTION_PROBE_REFRESH_AGE,
    SubscriptionBalance,
    SubscriptionProvider,
    SubscriptionWindow,
    subscription_account_key,
)
from base.db.sqlite.write import WriteConnectionRejectedError
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.lifecycle import run_bounded
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, probe_environment
from base.lm.harness import RateLimitObserved
from base.lm.harness.antigravity import antigravity_usage_command
from base.lm.harness.codex import JsonRpcError, TransportClosedError
from base.lm.harness.codex.probe import probe_rate_limits
from base.log import logger
from meiva_meta_harness.domain.birth.harness_cli_login import cli_login

_FRESHNESS = timedelta(minutes=30)
_RETRY_DELAY = timedelta(minutes=1)
_PROVIDER_COOLDOWN = timedelta(minutes=5)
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
_AGY_AUTH_EMAIL_RE = re.compile(r"\bapplyAuthResult:\s+email=[ \t]*([^\s,]+)")
_OPENAI_AUTH_CLAIM = "https://api.openai.com/auth"


@dataclass(slots=True)
class _ProbeState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    retry_at: datetime | None = None
    # When the Claude login was last confirmed.
    checked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class LocalSubscriptionBalances:
    node: str
    aliases: Mapping[SubscriptionProvider, str]
    clock: Callable[[], datetime]
    read_stored: Callable[[], tuple[SubscriptionBalance, ...]]
    persist: Callable[[SubscriptionBalance], bool]
    discard_prior: Callable[[SubscriptionProvider, str | None], None]
    antigravity: tuple[Path, Path] | None = None
    codex: tuple[Path, Path] | None = None
    claude: tuple[Path, Path] | None = None
    probe_log_dir: Path | None = None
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
    _claude_probe: _ProbeState = field(
        default_factory=_ProbeState, init=False, repr=False, compare=False
    )

    def read(self) -> tuple[SubscriptionBalance, ...]:
        now = self.clock()
        stored = self.read_stored()
        rows: list[SubscriptionBalance] = []
        providers: tuple[tuple[SubscriptionProvider, bool], ...] = (
            ("antigravity", self.antigravity is not None),
            ("claude", self.claude is not None),
            ("codex", self.codex is not None),
        )
        for provider, enabled in providers:
            if not enabled and provider not in self.aliases:
                continue
            reading = self._cached_reading(
                provider,
                self._fallback_account(provider),
                stored,
                now,
                allow_provider_identity=enabled,
            )
            if reading.observed_at is not None or (
                provider in self.aliases and (provider == "antigravity" or not enabled)
            ):
                rows.append(reading)
        return tuple(rows)

    def _fallback_account(self, provider: SubscriptionProvider) -> str:
        return self.aliases.get(provider) or subscription_account_key(self.node, kind="host")

    def _cached_reading(
        self,
        provider: SubscriptionProvider,
        account: str,
        rows: tuple[SubscriptionBalance, ...],
        now: datetime,
        *,
        allow_provider_identity: bool = False,
    ) -> SubscriptionBalance:
        stored = (
            row
            for row in rows
            if row.provider == provider
            and row.observed_at is not None
            and row.observed_at <= now
            and (
                row.account == account
                or (allow_provider_identity and row.account.startswith("id-"))
            )
        )
        return max(stored, key=lambda row: row.observed_at or _EPOCH, default=None) or (
            SubscriptionBalance(node=self.node, provider=provider, account=account)
        )

    def _select_account(
        self, provider: SubscriptionProvider, account: str | None
    ) -> SubscriptionBalance | None:
        stored = self.read_stored()
        if any(row.provider == provider and row.account != account for row in stored):
            self.discard_prior(provider, account)
        if account is None:
            return None
        return self._cached_reading(provider, account, stored, self.clock())

    def offers(self) -> tuple[tuple[SubscriptionProvider, str], ...]:
        """The accounts this Host can read a balance for, as far as it knows them without a
        probe."""
        now = self.clock()
        stored = self.read_stored()
        offers: list[tuple[SubscriptionProvider, str]] = []
        if self.antigravity is not None:
            offers.append(("antigravity", self._known_account("antigravity", stored, now)))
        if self.codex is not None:
            auth = read_codex_auth_identity(self.codex[1] / ".codex")
            account = (
                self._known_account("codex", stored, now)
                if auth is None
                else subscription_account_key(auth.user_id, kind="user")
            )
            offers.append(("codex", account))
        # Claude has no usage request: there is only a stored reading's login to confirm.
        if self.claude is not None and any(row.provider == "claude" for row in stored):
            offers.append(("claude", self._known_account("claude", stored, now)))
        return tuple(offers)

    def _known_account(
        self,
        provider: SubscriptionProvider,
        rows: tuple[SubscriptionBalance, ...],
        now: datetime,
    ) -> str:
        return self._cached_reading(
            provider,
            self._fallback_account(provider),
            rows,
            now,
            allow_provider_identity=True,
        ).account

    async def refresh(self, provider: SubscriptionProvider) -> bool:
        """Bring the stored reading of this Host's `provider` login up to date.

        True when it is: a reading younger than five minutes is kept as it is. A caller that
        arrives during a probe waits for it instead of starting another."""
        match provider:
            case "antigravity" if self.antigravity is not None:
                return await self._refresh_once(self._agy_probe, self._refresh_antigravity)
            case "codex" if self.codex is not None:
                return await self._refresh_once(
                    self._codex_probe, partial(self._refresh_codex, *self.codex)
                )
            case "claude" if self.claude is not None:
                return await self._refresh_once(
                    self._claude_probe, partial(self._refresh_claude_login, *self.claude)
                )
            case _:
                return False

    async def _refresh_once(
        self, state: _ProbeState, refresh: Callable[[], Awaitable[bool]]
    ) -> bool:
        async with state.lock:
            if state.retry_at is not None and self.clock() < state.retry_at:
                return False
            state.retry_at = None
            try:
                return await refresh()
            except JsonRpcError as error:
                state.retry_at = self.clock() + _PROVIDER_COOLDOWN
                logger.warning("Codex balance probe returned RPC error {}", error.code)
            except (
                OSError,
                SQLiteError,
                TransportClosedError,
                TypeError,
                WriteConnectionRejectedError,
            ) as error:
                state.retry_at = self.clock() + _RETRY_DELAY
                logger.warning("Unable to refresh subscription balance ({})", type(error).__name__)
        return False

    async def _refresh_antigravity(self) -> bool:
        now = self.clock()
        stored = await asyncio.to_thread(self.read_stored)
        reading = self._cached_reading(
            "antigravity",
            self._fallback_account("antigravity"),
            stored,
            now,
            allow_provider_identity=True,
        )
        if reading.is_recent_at(now):
            return True
        windows, detected_account = await asyncio.to_thread(self._probe_antigravity_cli)
        if not windows:
            self._agy_probe.retry_at = self.clock() + _PROVIDER_COOLDOWN
            return False
        account = detected_account or self._fallback_account("antigravity")
        _ = await asyncio.to_thread(self._select_account, "antigravity", account)
        return await self._store_probe("antigravity", account, windows, self._agy_probe)

    async def _refresh_codex(self, executable: Path, user_home: Path) -> bool:
        recent = False

        async def select_account(payload: dict[str, object]) -> str | None:
            nonlocal recent
            auth = await asyncio.to_thread(read_codex_auth_identity, user_home / ".codex")
            account = _codex_account(payload, self._fallback_account("codex"), auth)
            reading = await asyncio.to_thread(self._select_account, "codex", account)
            if reading is None:
                return None
            recent = reading.is_recent_at(self.clock())
            return None if recent else reading.account

        result = await probe_rate_limits(
            str(executable),
            cwd=user_home,
            environ=self._probe_environment(Harness.CODEX, user_home),
            timeout=_CODEX_RPC_TIMEOUT_S,
            select_account=select_account,
        )
        if result is None:
            return recent
        account, payload = result
        windows = parse_codex_rate_limits_json(payload)
        return await self._store_probe("codex", account, windows, self._codex_probe)

    async def _refresh_claude_login(self, executable: Path, user_home: Path) -> bool:
        # Claude Code has no usage endpoint; its windows arrive with ordinary turns. This check
        # keeps the stored sample tied to the login the CLI reports now, so a signed-out or
        # switched Host stops serving an old account's reading.
        checked = self._claude_probe.checked_at
        if checked is not None and self.clock() - checked < SUBSCRIPTION_PROBE_REFRESH_AGE:
            return True
        login = await asyncio.to_thread(
            cli_login,
            Harness.CLAUDE_CODE,
            str(executable),
            environment=self._probe_environment(Harness.CLAUDE_CODE, user_home),
            now=self.clock(),
        )
        if login.signed_in is None or (login.signed_in and login.account_email is None):
            return False
        account = (
            None
            if login.account_email is None
            else subscription_account_key(login.account_email, kind="email")
        )
        await asyncio.to_thread(self._confirm_claude_account, account)
        self._claude_probe.checked_at = self.clock()
        return True

    def _confirm_claude_account(self, account: str | None) -> None:
        with self._claude_lock:
            _ = self._select_account("claude", account)

    async def _store_probe(
        self,
        provider: SubscriptionProvider,
        account: str,
        windows: tuple[SubscriptionWindow, ...],
        state: _ProbeState,
    ) -> bool:
        now = self.clock()
        if not windows:
            state.retry_at = now + _PROVIDER_COOLDOWN
            return False
        persisted = await asyncio.to_thread(
            self.persist,
            SubscriptionBalance(
                node=self.node,
                provider=provider,
                account=account,
                observed_at=now,
                expires_at=now + _FRESHNESS,
                windows=windows,
            ),
        )
        if not persisted:
            state.retry_at = now + _RETRY_DELAY
        return persisted

    def _probe_environment(self, harness: Harness, user_home: Path) -> dict[str, str]:
        return probe_environment(
            harness.value,
            environ=self.environ,
            homes=ProcessHomes.from_environment(self.environ, user_home=user_home),
        )

    def _probe_antigravity_cli(self) -> tuple[tuple[SubscriptionWindow, ...], str | None]:
        if self.antigravity is None:
            return (), None
        executable, user_home = self.antigravity
        log_context = (
            nullcontext(None)
            if self.probe_log_dir is None
            else _private_probe_log(self.probe_log_dir)
        )
        try:
            with log_context as log_file:
                proc = run_bounded(
                    ProcessKind.EXTERNAL_PROBE,
                    antigravity_usage_command(executable, log_file=log_file),
                    ANTIGRAVITY_CLI_TIMEOUT_S,
                    harness=Harness.ANTIGRAVITY.value,
                    capture_output=True,
                    text=True,
                    env=self._probe_environment(Harness.ANTIGRAVITY, user_home),
                )
                if proc.returncode != 0:
                    logger.warning(
                        "Antigravity balance probe exited with status {}", proc.returncode
                    )
                    return (), None
                windows = parse_antigravity_usage_json(proc.stdout)
                if not windows:
                    logger.warning("Antigravity balance probe returned no usable quota windows")
                    return (), None
                account = None if log_file is None else _read_antigravity_log_account(log_file)
                return windows, account
        except subprocess.TimeoutExpired:
            logger.warning(
                "Antigravity balance probe timed out after {:.1f}s", ANTIGRAVITY_CLI_TIMEOUT_S
            )
            return (), None
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning("Antigravity balance probe failed ({})", type(error).__name__)
            return (), None

    async def observe_claude(self, event: RateLimitObserved) -> None:
        try:
            await asyncio.to_thread(self._observe_claude, event)
        except (OSError, SQLiteError, ValueError, OverflowError, WriteConnectionRejectedError):
            logger.warning("Unable to record an observed Claude subscription window")

    def _observe_claude(self, event: RateLimitObserved) -> None:
        with self._claude_lock:
            now = self.clock()
            window = _claude_window(event, now)
            if window is not None:
                self._write_claude(
                    event.account_key or self._fallback_account("claude"), window, now
                )

    def _write_claude(self, account: str, window: SubscriptionWindow, now: datetime) -> None:
        prior = self._select_account("claude", account)
        other_windows = tuple(
            old
            for old in (prior.windows if prior is not None else ())
            if old.name != window.name and (old.resets_at is None or old.resets_at > now)
        )
        observed_at = now
        expires_at = now + _FRESHNESS
        windows = (window,)
        if (
            other_windows
            and prior is not None
            and prior.observed_at is not None
            and prior.expires_at is not None
            and prior.expires_at > now
        ):
            observed_at = prior.observed_at
            expires_at = prior.expires_at
            windows = tuple(sorted((*other_windows, window), key=lambda current: current.name))
        _ = self.persist(
            SubscriptionBalance(
                node=self.node,
                provider="claude",
                account=account,
                observed_at=observed_at,
                expires_at=expires_at,
                windows=windows,
            )
        )


@dataclass(frozen=True, slots=True)
class CodexAuthIdentity:
    """The ChatGPT user and email claims of the login stored in Codex's `auth.json`."""

    user_id: str
    email: str


def read_codex_auth_identity(codex_home: Path) -> CodexAuthIdentity | None:
    """Read the identity claims of Codex's stored ChatGPT login, or `None` when unreadable.

    Only the `id_token` payload's user ID and email are read; tokens are never kept.
    """
    try:
        stored = object_of(json.loads, (codex_home / "auth.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    tokens = stored.get("tokens") if is_object_dict(stored) else None
    id_token = tokens.get("id_token") if is_object_dict(tokens) else None
    parts = id_token.split(".") if isinstance(id_token, str) else []
    if len(parts) != 3:
        return None
    try:
        claims = object_of(json.loads, urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    auth = claims.get(_OPENAI_AUTH_CLAIM) if is_object_dict(claims) else None
    user_id = auth.get("chatgpt_user_id") if is_object_dict(auth) else None
    email = claims.get("email") if is_object_dict(claims) else None
    if not isinstance(user_id, str) or not user_id.strip():
        return None
    if not isinstance(email, str) or not email.strip():
        return None
    return CodexAuthIdentity(user_id=user_id, email=email)


def _codex_account(
    payload: Mapping[str, object], fallback: str, auth: CodexAuthIdentity | None
) -> str | None:
    # The app-server response may omit account when there is no associated login.
    if not isinstance(payload.get("requiresOpenaiAuth"), bool):
        raise TypeError("Codex returned no account status")
    account = payload.get("account")
    if not is_object_dict(account) or account.get("type") != "chatgpt":
        return None
    user_id = payload.get("userId")
    if isinstance(user_id, str) and user_id.strip():
        return subscription_account_key(user_id, kind="user")
    email = account.get("email")
    if not isinstance(email, str) or not email.strip():
        return fallback
    # Older CLIs omit `userId`; the stored login supplies it only when it is the same account.
    if auth is not None and auth.email.strip().lower() == email.strip().lower():
        return subscription_account_key(auth.user_id, kind="user")
    return subscription_account_key(email, kind="email")


def parse_codex_rate_limits_json(payload: Mapping[str, object]) -> tuple[SubscriptionWindow, ...]:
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
        resets_at = _parse_codex_reset(raw_win.get("resetsAt"))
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


def _parse_codex_reset(raw: object) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        try:
            parsed = datetime.fromtimestamp(float(raw), tz=UTC)
        except (ValueError, OverflowError, OSError):
            return None
        return None if parsed == _EPOCH else parsed
    return _parse_reset(raw)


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


def _parse_agy_group(entry: object) -> list[SubscriptionWindow]:
    if not is_object_dict(entry):
        return []
    raw_name = entry.get("name")
    group = _AGY_GROUPS.get(raw_name.strip().lower()) if isinstance(raw_name, str) else None
    buckets = entry.get("buckets")
    if group is None or not is_object_list(buckets):
        return []
    return [w for b in buckets if (w := _parse_agy_bucket(b, group)) is not None]


@contextmanager
def _private_probe_log(log_dir: Path) -> Generator[Path]:
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_file = log_dir / "agy-usage.log"
    log_file.unlink(missing_ok=True)
    fd = os.open(log_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    try:
        yield log_file
    finally:
        log_file.unlink(missing_ok=True)


def parse_antigravity_auth_email(raw: str) -> str | None:
    matches = list(_AGY_AUTH_EMAIL_RE.finditer(raw))
    if not matches:
        return None
    email = matches[-1].group(1).strip()
    local, sep, domain = email.partition("@")
    if not sep or not local or not domain or "@" in domain:
        return None
    return email


def _read_antigravity_log_account(log_path: Path) -> str | None:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    email = parse_antigravity_auth_email(text)
    return None if email is None else subscription_account_key(email, kind="email")


def parse_antigravity_usage_json(raw: str) -> tuple[SubscriptionWindow, ...]:
    try:
        payload = object_of(json.loads, raw)
    except ValueError:
        return ()
    windows: list[SubscriptionWindow] = []
    seen: set[tuple[str, str]] = set()
    for entry in _extract_agy_groups(payload):
        for parsed in _parse_agy_group(entry):
            if (parsed.group, parsed.name) not in seen:
                seen.add((parsed.group, parsed.name))
                windows.append(parsed)
    return tuple(windows)


def _parse_agy_bucket(
    bucket: object, group: Literal["gemini", "claude_gpt"]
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
    reset = _parse_reset(bucket.get("reset_time"))
    name, minutes = slot
    return SubscriptionWindow(
        group=group,
        name=name,
        remaining_percent=float(fraction) * 100,
        duration_minutes=minutes,
        resets_at=reset,
    )


def _parse_reset(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        parsed = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (OverflowError, ValueError):
        return None
    if parsed == _EPOCH:
        return None
    return parsed
