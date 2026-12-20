from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .constants import LEASE_DEFAULT_SECONDS, LEASE_MAX_SECONDS, LEASE_MIN_SECONDS


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class _Lease:
    holder: str
    purpose: str
    acquired_at: datetime
    expires_at: datetime
    ttl_seconds: int


class DesktopLeaseManager:
    def __init__(self, *, now: Callable[[], datetime]) -> None:
        self._now = now
        self._lock = threading.Lock()
        self._lease: _Lease | None = None

    def _active_locked(self, current: datetime) -> _Lease | None:
        lease = self._lease
        if lease is None:
            return None
        if lease.expires_at <= current:
            self._lease = None
            return None
        return lease

    def _record(self, lease: _Lease, current: datetime) -> dict[str, object]:
        remaining = max(0, int((lease.expires_at - current).total_seconds()))
        return {
            "holder": lease.holder,
            "purpose": lease.purpose,
            "acquired_at": _iso(lease.acquired_at),
            "expires_at": _iso(lease.expires_at),
            "ttl_seconds": lease.ttl_seconds,
            "remaining_seconds": remaining,
        }

    def status(self) -> dict[str, object] | None:
        with self._lock:
            current = self._now().astimezone(UTC)
            lease = self._active_locked(current)
            return self._record(lease, current) if lease is not None else None

    def acquire(
        self,
        holder: str,
        purpose: str = "",
        ttl_seconds: int = LEASE_DEFAULT_SECONDS,
        *,
        force: bool = False,
    ) -> dict[str, object]:
        holder = holder.strip()
        if not holder:
            return {"ok": False, "code": "INVALID_HOLDER", "message": "holder is required"}
        ttl = max(LEASE_MIN_SECONDS, min(LEASE_MAX_SECONDS, int(ttl_seconds)))
        with self._lock:
            current = self._now().astimezone(UTC)
            active = self._active_locked(current)
            if active is not None and active.holder != holder and not force:
                lease = self._record(active, current)
                return {
                    "ok": False,
                    "code": "DESKTOP_LEASE_HELD",
                    "lease": lease,
                    "message": (
                        f"Desktop lease is currently held by '{active.holder}' "
                        f"({active.purpose or 'no purpose'}), "
                        f"{lease['remaining_seconds']}s remaining."
                    ),
                }
            acquired_at = (
                active.acquired_at if active is not None and active.holder == holder else current
            )
            self._lease = _Lease(
                holder=holder,
                purpose=purpose.strip(),
                acquired_at=acquired_at,
                expires_at=current + timedelta(seconds=ttl),
                ttl_seconds=ttl,
            )
            return {"ok": True, "lease": self._record(self._lease, current)}

    def renew(self, holder: str, ttl_seconds: int = LEASE_DEFAULT_SECONDS) -> dict[str, object]:
        holder = holder.strip()
        if not holder:
            return {"ok": False, "code": "INVALID_HOLDER", "message": "holder is required"}
        ttl = max(LEASE_MIN_SECONDS, min(LEASE_MAX_SECONDS, int(ttl_seconds)))
        with self._lock:
            current = self._now().astimezone(UTC)
            active = self._active_locked(current)
            if active is None:
                return {
                    "ok": False,
                    "code": "NO_ACTIVE_LEASE",
                    "message": "No active lease to renew",
                }
            if active.holder != holder:
                return {
                    "ok": False,
                    "code": "DESKTOP_LEASE_HELD",
                    "lease": self._record(active, current),
                    "message": f"Lease is held by '{active.holder}', not '{holder}'.",
                }
            self._lease = _Lease(
                holder=holder,
                purpose=active.purpose,
                acquired_at=active.acquired_at,
                expires_at=current + timedelta(seconds=ttl),
                ttl_seconds=ttl,
            )
            return {"ok": True, "lease": self._record(self._lease, current)}

    def release(self, holder: str = "", *, force: bool = False) -> dict[str, object]:
        holder = holder.strip()
        with self._lock:
            current = self._now().astimezone(UTC)
            active = self._active_locked(current)
            if active is None:
                return {"ok": True, "released": False, "message": "No active lease"}
            if not force and holder and active.holder != holder:
                return {
                    "ok": False,
                    "code": "DESKTOP_LEASE_HELD",
                    "lease": self._record(active, current),
                    "message": (f"Cannot release lease held by '{active.holder}' as '{holder}'."),
                }
            if not force and not holder:
                return {
                    "ok": False,
                    "code": "INVALID_HOLDER",
                    "lease": self._record(active, current),
                    "message": "Specify holder (or force=True) to release active lease.",
                }
            self._lease = None
            return {"ok": True, "released": True, "previous_holder": active.holder}

    def check_mutating_allowed(self, holder: str = "") -> dict[str, object] | None:
        holder = holder.strip()
        with self._lock:
            current = self._now().astimezone(UTC)
            active = self._active_locked(current)
            if active is None:
                return None
            if holder and active.holder == holder:
                return None
            lease = self._record(active, current)
            return {
                "ok": False,
                "code": "DESKTOP_LEASE_HELD",
                "lease": lease,
                "message": (
                    f"Desktop lease is held by '{active.holder}' "
                    f"(purpose: {active.purpose or 'unspecified'}, "
                    f"{lease['remaining_seconds']}s remaining). "
                    f"Pass matching holder='{active.holder}' or wait until released."
                ),
            }
