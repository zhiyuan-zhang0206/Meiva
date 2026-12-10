# meiva:note
# The reaper's remote-call loop.
#
# TTL-expired persistent shell sessions are killed on their home machines (`shells`), and the
# tracking rows of sessions a machine no longer lists are dropped (`shells` again). This loop dials
# other machines, so it runs apart from the database-only sweep (`sweep`): a slow or unreachable
# machine holds up this loop's next round, never a notice expiry.

from __future__ import annotations

import itertools
import logging

from psycopg_pool import ConnectionPool

from base.daemon import round_loop
from base.daemon.loop_health import LoopProgress
from base.db import Database
from base.db.scan import KeysetScan
from base.events.live.bus import EventBus
from base.telemetry.scan_metrics import report_scan
from ops.cluster.rpc import RpcClient
from services.upkeep.ttl_reaper import shells
from services.upkeep.ttl_reaper.config import TtlReaperConfig

_log = logging.getLogger(__name__)


# meiva:note
# One pass: reclaim expired shells, then drop tracking rows of sessions a machine no longer lists.
# `sweep` is the caller's cadence decision; the resident loop sweeps every round.
async def remote_round(
    pool: ConnectionPool,
    db: Database,
    bus: EventBus,
    progress: LoopProgress,
    config: TtlReaperConfig,
    rpc: RpcClient,
    *,
    sweep: bool = True,
    expired: KeysetScan[shells.ShellKey] | None = None,
    stale: KeysetScan[shells.ShellKey] | None = None,
) -> None:
    expired = expired if expired is not None else KeysetScan[shells.ShellKey]()
    reaped = await shells.reap_expired_shells(pool, db, bus, progress, config, rpc, scan=expired)
    report_scan("ttl-expired", expired, now=config.clock.monotonic())
    progress.beat()
    if reaped:
        _log.info("[ttl-reaper] reclaimed %d shell(s)", len(reaped))
    if not sweep:
        return
    stale = stale if stale is not None else KeysetScan[shells.ShellKey]()
    await shells.reap_stale_shells(pool, db, progress, config, rpc, scan=stale)
    report_scan("ttl-stale", stale, now=config.clock.monotonic())
    progress.beat()


async def remote_loop(
    pool: ConnectionPool,
    db: Database,
    bus: EventBus,
    progress: LoopProgress,
    config: TtlReaperConfig,
    rpc: RpcClient,
) -> None:
    """The remote-call phases as a resident sequential loop."""
    rounds = itertools.count()
    expired, stale = KeysetScan[shells.ShellKey](), KeysetScan[shells.ShellKey]()

    async def one_round() -> None:
        sweep = next(rounds) % shells.SWEEP_EVERY_ROUNDS == 0
        await remote_round(
            pool, db, bus, progress, config, rpc, sweep=sweep, expired=expired, stale=stale
        )

    await round_loop.run_rounds("remote", progress, config.poll_interval_s, one_round)
