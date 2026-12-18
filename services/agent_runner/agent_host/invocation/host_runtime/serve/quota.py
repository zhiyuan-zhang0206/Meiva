"""Host-local subscription evidence and ordered fallback selection."""

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict

from base.agents.inbox.host_write import (
    InboundRequest,
    NotCurrentHostError,
    OperationKey,
    OriginPrincipal,
)
from base.agents.inbox.sqlite_store import read_receipt
from base.agents.incarnation.host_sdk import RestartSelf
from base.api_contracts.agent_contract import Harness
from base.api_contracts.status import SubscriptionAccount, SubscriptionBalance, SubscriptionWindow
from base.host.private_storage import open_private_file, write_private_bytes
from base.lm.harness import HarnessQuotaExhaustedError
from base.lm.system_note import wrap_system_note
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites

from ...host_turn import HostTurnExecutor
from ...host_turn_store import read_turn
from ...host_turn_types import (
    HARNESS_HANDOFF_KIND,
    QUOTA_WARNING_KIND,
    QUOTA_WARNING_PREFIX,
    HostTurnStatus,
    QuotaWarningNote,
)
from ..interactions.operator_contracts import (
    PendingHarnessRestart,
    QuotaFallbackEntry,
    QuotaTransition,
    StoredRuntimePin,
)
from ..interactions.runtime_overrides import RuntimeHarnesses
from ..peer.host_status import HostStatusService
from ..peer.operator_activity import WorkerIdentity
from ..peer.queue_workers import QueueWake
from ..provider_settings import FallbackCatalogue
from ..sdk.host_sdk import HostSDKServer
from .host_process import HostProcess

_USED_WARNING_THRESHOLD = 90
_BALANCE_READ_INTERVAL = timedelta(seconds=5)
_PROVIDER: Mapping[Harness, Literal["claude", "codex", "antigravity"]] = {
    Harness.CLAUDE_CODE: "claude",
    Harness.CODEX: "codex",
    Harness.ANTIGRAVITY: "antigravity",
}
_SYSTEM = OriginPrincipal("system")


class QuotaFaultReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    observed_at: AwareDatetime
    resets_at: AwareDatetime | None

    def active(self, now: datetime) -> bool:
        return self.observed_at <= now and (self.resets_at is None or self.resets_at > now)


@dataclass(frozen=True, slots=True)
class AccountQuota:
    account: SubscriptionAccount
    exhausted: QuotaFaultReceipt | None
    warnings: tuple[SubscriptionWindow, ...]

    def reason(self) -> str:
        if self.exhausted is None:
            raise ValueError("The subscription account is not exhausted")
        reset = self.exhausted.resets_at
        cutoff = " (reset time unavailable)" if reset is None else f" until {reset.isoformat()}"
        return f"account {self.account.account} exhausted{cutoff}"


def subscription_account(
    harness: Harness, accounts: tuple[SubscriptionAccount, ...], claude_account: str | None
) -> SubscriptionAccount | None:
    provider = _PROVIDER.get(harness)
    if provider is None:
        return None
    configured = tuple(row for row in accounts if row.provider == provider)
    if not configured:
        return SubscriptionAccount(provider=provider, account=provider)
    if len(configured) == 1:
        return configured[0]
    if provider == "claude" and claude_account is not None:
        return SubscriptionAccount(provider=provider, account=claude_account)
    return None


def _active_windows(balance: SubscriptionBalance, now: datetime) -> tuple[SubscriptionWindow, ...]:
    return tuple(
        window for window in balance.windows if (window.resets_at is None or window.resets_at > now)
    )


def _balance_fault(
    balance: SubscriptionBalance,
    windows: tuple[SubscriptionWindow, ...],
    observed: datetime,
    fault: QuotaFaultReceipt | None,
) -> QuotaFaultReceipt | None:
    empty = tuple(window for window in windows if window.remaining_percent == 0)
    if balance.provider == "antigravity" and not {"gemini", "claude_gpt"}.issubset(
        window.group for window in empty
    ):
        return None
    if not empty:
        return None
    resets = [window.resets_at for window in empty if window.resets_at is not None]
    if fault is not None and fault.resets_at is not None:
        resets.append(fault.resets_at)
    return QuotaFaultReceipt(observed_at=observed, resets_at=max(resets, default=None))


def _fault_still_applies(
    fault: QuotaFaultReceipt, observed: datetime, *, fresh: bool, has_windows: bool
) -> bool:
    return (
        fault.resets_at is not None or not fresh or not has_windows or observed <= fault.observed_at
    )


def account_quota(
    account: SubscriptionAccount,
    balance: SubscriptionBalance | None,
    fault: QuotaFaultReceipt | None,
    now: datetime,
) -> AccountQuota:
    active = fault if fault is not None and fault.active(now) else None
    if balance is None or balance.observed_at is None or balance.observed_at > now:
        return AccountQuota(account, active, ())
    fresh = balance.expires_at is not None and balance.expires_at > now
    windows = _active_windows(balance, now) if fresh else ()
    exhausted = _balance_fault(balance, windows, balance.observed_at, active)
    if exhausted is not None:
        return AccountQuota(account, exhausted, ())
    if active is not None and _fault_still_applies(
        active, balance.observed_at, fresh=fresh, has_windows=bool(windows)
    ):
        return AccountQuota(account, active, ())
    warnings = tuple(
        w
        for w in windows
        if w.resets_at is not None and 0 < w.remaining_percent <= 100 - _USED_WARNING_THRESHOLD
    )
    return AccountQuota(account, None, warnings)


async def next_fallback(
    current: Harness,
    choices: tuple[QuotaFallbackEntry, ...],
    available: Callable[[QuotaFallbackEntry], Awaitable[bool]],
) -> QuotaFallbackEntry | None:
    position = next((index for index, entry in enumerate(choices) if entry.harness is current), -1)
    for entry in choices[position + 1 :]:
        if await available(entry):
            return entry
    return None


class AccountQuotas:
    def __init__(
        self,
        accounts: tuple[SubscriptionAccount, ...],
        claude_account: str | None,
        home: Path,
        clock: Callable[[], datetime],
        read: Callable[[], tuple[SubscriptionBalance, ...]],
    ) -> None:
        self.accounts = {
            harness: account
            for harness in _PROVIDER
            if (account := subscription_account(harness, accounts, claude_account)) is not None
        }
        self.home, self.clock, self.read = home, clock, read
        self._readings: dict[tuple[str, str], SubscriptionBalance] = {}
        self._faults: dict[SubscriptionAccount, QuotaFaultReceipt] = {}
        self._read_at: datetime | None = None
        self._read_failed = False
        self._lock = asyncio.Lock()

    def _path(self, account: SubscriptionAccount) -> Path:
        return self.home / "subscription-balances" / f"{account.provider}-{account.account}.fault"

    def load(self) -> None:
        for account in self.accounts.values():
            try:
                path = self._path(account)
                with os.fdopen(open_private_file(str(path), os.O_RDONLY), "rb") as stream:
                    self._faults[account] = QuotaFaultReceipt.model_validate_json(stream.read(4096))
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                logger.warning("Could not read subscription quota fault for {}", account.account)

    async def state(self, harness: Harness) -> AccountQuota | None:
        account = self.accounts.get(harness)
        if account is None:
            return None
        async with self._lock:
            now = self.clock()
            if self._read_at is None or now - self._read_at >= _BALANCE_READ_INTERVAL:
                self._read_at = now
                await self._refresh_readings()
            prior = self._faults.get(account)
            state = account_quota(
                account, self._readings.get((account.provider, account.account)), prior, now
            )
            if state.exhausted is None:
                await self._remember(account, prior, None)
            return state

    async def _refresh_readings(self) -> None:
        try:
            readings = await asyncio.to_thread(self.read)
        except (OSError, SQLiteError, ValueError):
            if not self._read_failed:
                logger.warning("Could not read local subscription balances")
            self._read_failed = True
            self._readings.clear()
        else:
            self._read_failed = False
            self._readings = {(row.provider, row.account): row for row in readings}

    async def fault(self, harness: Harness, error: HarnessQuotaExhaustedError) -> None:
        account = self.accounts.get(harness)
        if account is None:
            return
        async with self._lock:
            now = self.clock()
            self._read_at = None
            previous = self._faults.get(account)
            reset = (
                error.resets_at if error.resets_at is not None and error.resets_at > now else None
            )
            if previous is not None and previous.active(now) and previous.resets_at is not None:
                reset = previous.resets_at if reset is None else max(reset, previous.resets_at)
            fault = QuotaFaultReceipt(observed_at=now, resets_at=reset)
            await self._remember(account, previous, fault)

    async def _remember(
        self,
        account: SubscriptionAccount,
        prior: QuotaFaultReceipt | None,
        fault: QuotaFaultReceipt | None,
    ) -> None:
        if fault is None and prior is None:
            return
        if prior == fault:
            return
        try:
            if fault is None:
                _ = self._faults.pop(account, None)
                await asyncio.to_thread(self._path(account).unlink, missing_ok=True)
            else:
                self._faults[account] = fault
                await asyncio.to_thread(
                    write_private_bytes, self._path(account), fault.model_dump_json().encode()
                )
        except OSError:
            logger.warning("Could not persist subscription quota state for {}", account.account)

    def blocked(self, harness: Harness) -> bool:
        account = self.accounts.get(harness)
        if account is None:
            return False
        now = self.clock()
        return (
            account_quota(
                account,
                self._readings.get((account.provider, account.account)),
                self._faults.get(account),
                now,
            ).exhausted
            is not None
        )


def warning_key(state: AccountQuota, window: SubscriptionWindow) -> str:
    account = state.account
    if window.resets_at is None:
        raise ValueError("A quota warning needs a window reset")
    identity = (
        f"{account.provider}:{account.account}:{window.group}:{window.name}:"
        f"{window.resets_at.isoformat()}"
    )
    return f"{QUOTA_WARNING_PREFIX}{sha256(identity.encode()).hexdigest()}"


def quota_warning(
    state: AccountQuota,
    window: SubscriptionWindow,
    target: QuotaFallbackEntry | None,
    *,
    self_restart: bool,
) -> str:
    account = state.account
    reset = window.resets_at
    if reset is None:
        raise ValueError("A quota warning needs a window reset")
    text = (
        f"Subscription account {account.account} ({account.provider}) has used "
        f"{100 - window.remaining_percent:.0f}% of its {window.name} window. "
        f"It resets at {reset.isoformat()}."
    )
    if target is None:
        return f"{text} No fallback harness is currently available."
    text = f"{text} The next fallback is {target.harness.value} ({target.model})."
    if not self_restart:
        return f"{text} Write a catch-up letter before the window runs out."
    overlay = {"harness": target.harness.value, "llm_model": target.model}
    if target.reasoning_effort is not None:
        overlay["reasoning_effort"] = target.reasoning_effort
    return (
        f"{text} To switch at turn end, call "
        f"meiva.self.restart(message=<catch-up letter>, config_overlay={overlay!r})."
    )


def _warning_claim_active(conn: Connection, inbox_id: int) -> bool:
    turn = read_turn(conn, inbox_id)
    return turn is not None and turn.status is HostTurnStatus.RUNNING and not turn.cancel_requested


def record_quota_note(
    writes: HostLocalWrites,
    agent: UUID,
    key: str,
    text: str,
    clock: Callable[[], datetime],
    *,
    transition: QuotaTransition | None,
    claim: tuple[int, datetime] | None,
) -> bool | None:
    kind = HARNESS_HANDOFF_KIND if transition is not None else QUOTA_WARNING_KIND
    payload = None if transition is None else transition.model_dump_json()
    request = InboundRequest(
        agent, _SYSTEM, OperationKey(key), kind, wrap_system_note(text), payload
    )
    with writes.local_turn_transaction(agent, write=True) as (conn, state):
        if not state.writable:
            return None
        if claim is not None:
            inbox_id, reset = claim
            if not _warning_claim_active(conn, inbox_id) or reset <= clock():
                return None
        if read_receipt(conn, agent, _SYSTEM, request.operation_key):
            return False
        if claim is not None and claim[1] <= clock():
            return None
        _ = writes.stage_inbound(conn, request, target=agent)
    return True


class QuotaFallback:
    def __init__(
        self,
        accounts: AccountQuotas,
        writes: HostLocalWrites,
        pin: Callable[[UUID], StoredRuntimePin | None],
        available: Callable[[UUID, QuotaFallbackEntry], Awaitable[bool]],
        switch: Callable[[UUID, QuotaFallbackEntry, QuotaTransition], Awaitable[bool]],
        notify: Callable[[UUID], None],
        *,
        timeline: Callable[[UUID], None],
        pending: Callable[[UUID], PendingHarnessRestart | None],
        queue_restart: Callable[[UUID, PendingHarnessRestart], None],
        current: Callable[[UUID], Harness | None],
        self_restart: bool,
    ) -> None:
        self.accounts, self.writes, self.pin = accounts, writes, pin
        self.available, self.switch, self.notify = available, switch, notify
        self.pending, self.queue_restart, self.current = pending, queue_restart, current
        self.self_restart = self_restart
        self.timeline = timeline
        self._warned: dict[UUID, dict[str, datetime]] = {}
        self._announced: dict[UUID, str] = {}
        self._note_write_failed = False

    async def record_fault(self, harness: Harness, error: HarnessQuotaExhaustedError) -> None:
        await self.accounts.fault(harness, error)

    def can_retry(self, agent: UUID, harness: Harness) -> bool:
        pin = self.pin(agent)
        return pin is not None and bool(pin.quota_fallback) and self.accounts.blocked(harness)

    def can_steer(self, agent: UUID, harness: Harness) -> bool:
        if self.pending(agent) is not None:
            return False
        return not self.can_retry(agent, harness)

    async def _available(self, agent: UUID, entry: QuotaFallbackEntry) -> bool:
        state = await self.accounts.state(entry.harness)
        if entry.harness is not Harness.MEIVA and (state is None or state.exhausted is not None):
            return False
        return await self.available(agent, entry)

    async def request_restart(
        self, agent: UUID, request: RestartSelf, authorize: Callable[[], None]
    ) -> None:
        current = self.current(agent)
        overlay = request.config_overlay
        if current is None or current is overlay.harness:
            raise ValueError("Self restart requires a different available harness")
        target = QuotaFallbackEntry(
            harness=overlay.harness,
            model=overlay.llm_model,
            reasoning_effort=overlay.reasoning_effort,
        )
        if not await self._available(agent, target):
            raise ValueError("The requested harness cannot run this model on this host")
        authorize()
        if self.current(agent) is not current:
            raise ValueError("The caller's harness changed during validation")
        transition = QuotaTransition(
            from_harness=current,
            to_harness=target.harness,
            reason="the Agent requested a switch at turn end",
            decided_at=self.accounts.clock(),
            letter=request.message,
        )
        self.queue_restart(agent, PendingHarnessRestart(target=target, transition=transition))
        self.notify(agent)

    async def _note(
        self,
        agent: UUID,
        key: str,
        text: str,
        *,
        transition: QuotaTransition | None = None,
        claim: tuple[int, datetime] | None = None,
    ) -> bool | None:
        try:
            inserted = await asyncio.to_thread(
                record_quota_note,
                self.writes,
                agent,
                key,
                text,
                self.accounts.clock,
                transition=transition,
                claim=claim,
            )
        except NotCurrentHostError:
            return None
        except (OSError, SQLiteError):
            if not self._note_write_failed:
                logger.warning("Could not persist a subscription quota note")
                self._note_write_failed = True
            return None
        if inserted:
            self.timeline(agent)
        return inserted

    async def _transition_note(self, agent: UUID, harness: Harness) -> bool:
        pin = self.pin(agent)
        transition = None if pin is None else pin.quota_transition
        if transition is None:
            return True
        origin = transition.from_harness.value
        identity = (
            f"{origin}:{harness.value}:{transition.decided_at.isoformat()}:{transition.reason}"
        )
        key = f"quota-switch:{sha256(identity.encode()).hexdigest()}"
        if self._announced.get(agent) == key:
            return True
        recorded = await self._note(
            agent,
            key,
            f"Harness switched from {origin} to {harness.value} because {transition.reason}.",
            transition=transition,
        )
        if recorded is None:
            return False
        self._announced[agent] = key
        return True

    async def warn(
        self, agent: UUID, harness: Harness, inbox_id: int
    ) -> tuple[QuotaWarningNote, ...]:
        state = await self.accounts.state(harness)
        if state is None or not state.warnings:
            return ()
        now = self.accounts.clock()
        warned = {key: reset for key, reset in self._warned.get(agent, {}).items() if reset > now}
        self._warned[agent] = warned
        pending = tuple(
            (warning_key(state, window), window)
            for window in state.warnings
            if window.resets_at is not None and window.resets_at > now
        )
        if all(key in warned for key, _ in pending):
            return ()
        pin = self.pin(agent)
        choices = () if pin is None else pin.quota_fallback or ()
        target = await next_fallback(harness, choices, partial(self._available, agent))
        return await self._write_warnings(agent, inbox_id, state, pending, warned, target)

    async def _write_warnings(
        self,
        agent: UUID,
        inbox_id: int,
        state: AccountQuota,
        pending: tuple[tuple[str, SubscriptionWindow], ...],
        warned: dict[str, datetime],
        target: QuotaFallbackEntry | None,
    ) -> tuple[QuotaWarningNote, ...]:
        notes: list[QuotaWarningNote] = []
        for key, window in pending:
            reset = window.resets_at
            if key in warned or reset is None or reset <= self.accounts.clock():
                continue
            text = quota_warning(state, window, target, self_restart=self.self_restart)
            inserted = await self._note(agent, key, text, claim=(inbox_id, reset))
            if inserted is not None:
                warned[key] = reset
            if inserted:
                notes.append(QuotaWarningNote(text, reset))
        return tuple(notes)

    async def _apply(
        self,
        agent: UUID,
        target: QuotaFallbackEntry,
        transition: QuotaTransition,
        pending: PendingHarnessRestart | None,
    ) -> bool:
        if not await self._available(agent, target):
            return False
        if pending != self.pending(agent) or self.current(agent) is not transition.from_harness:
            return False
        if not await self.switch(agent, target, transition):
            return False
        return await self._transition_note(agent, target.harness)

    async def admit(self, agent: UUID, harness: Harness) -> bool:
        if not await self._transition_note(agent, harness):
            return False
        pending = self.pending(agent)
        if pending is not None:
            applied = await self._apply(agent, pending.target, pending.transition, pending)
            if applied or self.current(agent) != harness:
                return applied
        state = await self.accounts.state(harness)
        if state is None or state.exhausted is None:
            return True
        pin = self.pin(agent)
        choices = () if pin is None else pin.quota_fallback or ()
        if not choices:
            return True
        if self.pending(agent) is not None:
            return False
        target = await next_fallback(harness, choices, partial(self._available, agent))
        if target is None:
            return False
        transition = QuotaTransition(
            from_harness=harness,
            to_harness=target.harness,
            reason=state.reason(),
            decided_at=self.accounts.clock(),
        )
        return await self._apply(agent, target, transition, None)


async def bind_quota_fallback(
    process: HostProcess,
    home: Path,
    harnesses: RuntimeHarnesses,
    turns: HostTurnExecutor,
    inbox: QueueWake,
    roster: dict[UUID, Harness],
    workers: dict[UUID, WorkerIdentity],
    status: HostStatusService,
    sdk: HostSDKServer,
) -> QuotaFallback:
    config = process.config
    claude = config.claude_balance_source
    accounts = AccountQuotas(
        config.subscription_balances,
        None if claude is None else claude.account,
        home,
        process.clock.now,
        status.local_balances,
    )
    await asyncio.to_thread(accounts.load)
    catalogue = FallbackCatalogue(config, process.user_home, process.environ, process.clock.now)

    async def available(agent: UUID, entry: QuotaFallbackEntry) -> bool:
        if entry.harness is not Harness.MEIVA:
            return await catalogue.supports(entry.harness, entry.model, entry.reasoning_effort)
        fallback = process.native_fallbacks
        configured = harnesses.store.entries[agent]
        if fallback is None or (configured.native_fallback is None and configured.native is None):
            return False
        pin = StoredRuntimePin(
            harness=entry.harness, model=entry.model, reasoning_effort=entry.reasoning_effort
        )
        try:
            profile = harnesses.store.effective(agent, pin)
            return await asyncio.to_thread(fallback.prepare, profile)
        except (OSError, ValueError):
            return False

    def notify(agent: UUID) -> None:
        inbox.wake(agent)
        turns.notify_timeline(agent)

    fallback = QuotaFallback(
        accounts,
        harnesses.store.writes,
        harnesses.store.pin,
        available,
        partial(harnesses.quota_switch, roster=roster, workers=workers),
        notify,
        timeline=turns.notify_timeline,
        pending=harnesses.store.pending,
        queue_restart=harnesses.store.queue_restart,
        current=harnesses.active_harness,
        self_restart=config.enable_sdk,
    )
    if config.enable_sdk:
        sdk.restart = fallback.request_restart
    return fallback
