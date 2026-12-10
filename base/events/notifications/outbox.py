from __future__ import annotations

from psycopg_pool import ConnectionPool

from base.db.scan import KeysetScan, isolated_item
from base.events.notifications.publish import SyncPublisher, announce_sync
from base.events.notifications.store import pending_sync

# meiva:note
# The outbox consumer: `notification_events.announced_at IS NULL` means a producer
# committed a delivery and no process published its live `notification` event,
# because the transport failed the announce or the process died between the
# producing commit and the publish. This module turns those rows back into live
# events.
# meiva:link base/events/notifications/README.md


# meiva:note
# Producers stage a row inside their own transaction and never announce it, so
# every committed unannounced row is owed to this sweep. A failed publish leaves
# the row unannounced, which is the condition that brings the next sweep back to
# it — so a Redis outage delays pushes instead of dropping them. Re-announcing a
# row whose mark was lost is at-least-once on purpose: clients deduplicate on
# `notification_id`, and a duplicate ping is cheaper than a missing decision.
# meiva:link base/events/notifications/README.md
def republish_pending(
    pool: ConnectionPool,
    bus: SyncPublisher | None,
    *,
    limit: int,
    scan: KeysetScan[int] | None = None,
) -> int:
    if bus is None:
        return 0
    scan = scan if scan is not None else KeysetScan[int]()
    ids = pending_sync(pool, scan, limit=limit)
    announced = 0
    for notification_id in ids:
        with isolated_item(
            "notification-outbox", f"notification {notification_id}", on_skip=scan.skip
        ):
            if announce_sync(pool, bus, notification_id):
                announced += 1
    scan.advance(ids, limit)
    return announced
