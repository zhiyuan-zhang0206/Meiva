# Delivery watchdog

The gateway observes stalled pending messages and retires stale inputs. The
agent host owns admission and the fallback scan for pending inputs. Redis wakes
are latency hints and the inbox is the durable source of work.

`MEIVA_DELIVERY_WATCHDOG_ENABLED` controls the daemon; its thirty-second default
scan interval is an observation cadence, not a recovery deadline. `/healthz`
reports loop progress. A process-local alerted set avoids repeat alerts while
a row stays pending, but does not survive a restart. Alert-layer rules own
cross-restart debounce. Old dispatch/poison and dedup table rows are left in
place; the runtime no longer reads or writes them.

Entry points are `services/wake/delivery_watchdog/daemon.py`,
`services/wake/delivery_watchdog/dead_letter.py`. See
[Delivery Watchdog Jobs](jobs/jobs.md) and
[Database Layer](../../../../agent/db/docs/db.md).

The executable entry captures one loaded image and supplies one ProcessDbGate-backed
database factory to both its event pipeline and scan pool. The health server uses
the same image; importing the module does not initialize process logging.

The service entry retains its prepared `ConfigBoot` and resolved unit runtime
path. Endpoint and pidfile operations borrow those inputs through
`ServiceEndpoints.from_boot`; each original lookup reads the same live view.
The work and logging database factory calls `db_config_from_boot` at each
handle creation and retains the entry gate and lazy machine host reader.
Schema checks, health-before-pool ordering and shutdown stay at their original
boundaries. Business-specific configuration slices keep their existing readers.
