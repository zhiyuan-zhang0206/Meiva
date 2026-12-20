"""Process identity and launch metadata exchanged by the PTY service.

On Linux, a wall-clock step may move `/proc/stat`'s `btime`, which makes psutil's epoch
`create_time()` drift for a still-live pid. `starttime` records `/proc/<pid>/stat`
field 22 instead: clock ticks since boot are monotonic and therefore the stable
process identity when available; `create_time` is the identity where
`/proc` is unavailable (macOS).
"""

from __future__ import annotations

from dataclasses import dataclass

from base.native_process.kernel_identity import pid_starttime_ticks


@dataclass(frozen=True)
class SessionRecord:
    """A launched background session's identity + provenance.

    `pid` + `starttime` are the liveness key on Linux; `create_time` is the
    fallback where `/proc` is unavailable. A matching process
    start-time defeats pid recycling. `cmd` / `cwd` / `started_at` are diagnostic
    provenance.
    """

    pid: int
    create_time: float
    cmd: str
    cwd: str
    started_at: float
    starttime: int | None = None
    control_mode: str | None = None
    # Process group reported by the service, when available.
    pgid: int | None = None

    def identifies(
        self,
        pid: int,
        *,
        observed_starttime: int | None = None,
        has_observed_starttime: bool = False,
    ) -> bool | None:
        """Whether `pid` is this record's process by its stable Linux identity.

        False proves the pid is another process; None means a record without
        `starttime` or an unavailable `/proc` reading, whose callers fall back
        to `create_time`.
        """
        if pid != self.pid:
            return False
        if self.starttime is None:
            return None
        actual_starttime = (
            observed_starttime if has_observed_starttime else pid_starttime_ticks(pid)
        )
        if actual_starttime is None:
            return None
        return actual_starttime == self.starttime
