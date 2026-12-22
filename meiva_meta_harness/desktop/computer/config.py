from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ComputerUseConfig:
    computer_use_lease_s: float
    computer_use_queue_timeout_s: float
    computer_use_loop_stall_s: float
    computer_use_shutdown_drain_s: float


# meiva:note
# The computer-use daemon's windows (seconds): the screen-ownership lease, how long a request
# queues for the screen, the run-loop stall window and the shutdown
# drain.
COMPUTER_USE_CONFIG = ComputerUseConfig(
    computer_use_lease_s=600.0,
    computer_use_queue_timeout_s=30.0,
    computer_use_loop_stall_s=180.0,
    computer_use_shutdown_drain_s=5.0,
)


# meiva:note
# Below this a misconfigured window would restart a healthy daemon.
_MIN_STALL_S = 1.0


# meiva:note
# The window actually used for a configured one: never below the floor.
def effective_stall_s(configured_s: float) -> float:
    return max(configured_s, _MIN_STALL_S)


# meiva:note
# How often the loop re-beats: the base cadence, shrunk to a third of a small window so an
# user tuning the window down cannot trip a healthy loop.
def beat_interval_s(beat_s: float, stall_s: float) -> float:
    return min(beat_s, stall_s / 3)


# meiva:note
# Whether the loop has gone more than `stall_s` seconds without a beat.
def loop_is_silent(*, now: float, last_beat: float, stall_s: float) -> bool:
    return now - last_beat > stall_s


DEFAULT_LEASE_S = 600.0
MIN_LEASE_SECONDS = 30
MAX_LEASE_SECONDS = 3600
LEASE_REMINDER_LEAD_SECONDS = 180.0
NO_LOCAL_DESKTOP_ERR = "no local desktop available on this host"


def clamp_lease_ttl_seconds(raw: object, *, default_s: float) -> int | None:
    if raw is None:
        return max(MIN_LEASE_SECONDS, min(MAX_LEASE_SECONDS, round(default_s)))
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
        return None
    return max(MIN_LEASE_SECONDS, min(MAX_LEASE_SECONDS, round(raw)))
