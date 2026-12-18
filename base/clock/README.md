# Clock and timers

`base/clock/` holds the two handles a component reads time through, so that a test
controls time without patching `time` or `asyncio`.

## Wall clock

`Clock` carries a timezone, whether that name is authoritative for this process, and
whether agent-facing timestamps carry the weekday. The host's system timezone is the only
timezone authority ([host config topology](../../docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md)):
a composition root builds its clock once with `system_clock(environ)` (in `system_zone.py`), which resolves `TZ` (else
the `/etc/localtime` link, `base.clock.system_zone`) and is authoritative for that zone. A
schedule that runs in another zone is launched with `TZ` set to it. Components take the `Clock`,
never a setting. `now()` is the injectable time source and `format_timestamp` is the single
agent-facing timestamp representation.

`zone()` treats an absent or unparseable authority as the host-zone signal, while
`explicit_zone()` uses the configured timezone. Timestamp formatting converts timezone-aware
database or injected values into the clock's zone. The standing context note supplies that zone
once, so each timestamp omits a zone suffix: `%Z` would repeat a known fact and can be ambiguous
across DST or regions.

`base.clock` never imports configuration. The cold test launches a fresh isolated interpreter
with an uncreated home. Its stdlib-only child installs an import blocker for `base.config` before
importing any Clock symbol, then exercises wall formatting, `system_clock` and
synchronous/asynchronous timer delegation. The parent checks the complete child exit and confirms
that the home is still absent. A subprocess is essential here: the pytest worker has already
imported application configuration.

## Elapsed time and waiting

`Timers` is a three-method port: `monotonic()`, `sleep(seconds)` and
`await asleep(seconds)`. A component that a test has to drive takes `timers: Timers`
as a required argument, with no default, and calls it in place of `time.monotonic`,
`time.sleep` and `asyncio.sleep`. A component that needs only elapsed time takes
`Timers` and needs no timezone configuration.

Only differences between monotonic readings carry meaning. Synchronous sleep
blocks the caller's thread; asynchronous sleep suspends its task while allowing
other event-loop tasks to run. Supplying a Timers does not turn unrelated native
blocking operations into virtual-time operations.

- `SYSTEM_TIMERS` is the real implementation. The composition root passes it down.
- `Clock` carries a `Timers` and satisfies `Timers` by delegating to it, so a component
  that needs both the wall clock and elapsed time takes one `Clock` and one argument
  goes all the way down. `Clock(config, timers=...)` requires it; there is no default.
  A root writes `Clock(config, timers=SYSTEM_TIMERS)`; `system_clock(environ)` is the
  production constructor and uses `SYSTEM_TIMERS` itself. `now=` replaces only the wall
  clock.
- `ManualTimers` (`base/clock/tests/manual_timers.py`) is the test double. It never
  waits: `sleep` and `asleep` move a virtual `monotonic()` forward by the requested
  amount and append the request to `sleeps`, and `advance(seconds)` moves it by hand.
  Its `now()` is a wall clock that moves with that virtual time, so
  `Clock(config, timers=manual, now=manual.now)` gives a component both from one
  source. `asleep` yields to the event loop once, as `asyncio.sleep` does, and a
  negative `sleep` raises like `time.sleep`.

### Deadlines

`Deadline` pairs an instant on a `Timers` clock with the timers that measure it.
`Deadline.after(timers, seconds)` builds one and `left()` returns the seconds still
available (`None` once the deadline is spent). A bounded wait takes one `Deadline`
instead of a bare float deadline plus a separate `Timers`, so the wait cannot read a
clock its caller did not choose: the shell that owns the budget builds the value once
from `CommandRuntime.timers` and hands it down. Crossing to an interface that takes a bare
float has two forms. One that measures the instant against its own `time.monotonic()` — the
ownership capture, the stop journal's record — takes `.at`, which is the same instant only
while the deadline's timers are the process clock. One that takes a span — `asyncio.wait_for`,
a socket timeout — takes `left()`, or a caller's `remaining()` where a spent budget must
raise.

The single Clock implementation is retained: injection does not create a second
timezone policy or require parallel wall-clock and timer arguments. Replacing
`now` changes wall time only; native monotonic time remains owned by the supplied
Timers. ManualTimers is a sequential test double, not a concurrent scheduler: its
waits immediately advance shared virtual time. It does not establish correctness
for real blocking I/O or cross-task deadline races.

`base/deploy/timing.py` defines another class named `Clock`: the registry that gives
each timing constant its place in the clock lattice. It has nothing to do with this
module.

## Identifiers

`base.clock.ids.new_uuid(rng)` is the one way a component above `base` makes an identifier, an
idempotency key or a record name: the 128 bits of a version 4 UUID drawn from the `random.Random`
its process root built. It reads no entropy of its own, so the root chooses the source (a
`SystemRandom` where the id must be unguessable) and a test that hands in a seeded generator gets
the same identifiers on every run. A component does not take an id callable; it takes the generator.

## Debt boundary

`meizel` records four debts against `base/clock/__init__.py`: the wall-clock read behind
`Clock`'s `now` default, the two `_SystemTimers` reads, and the settings import that builds the
clock configuration. They are the same fact from four sides — this module is where the tree
takes the world's time, and it is also where the pure `Clock` lives, so no split removes the
effect without moving a name that hundreds of importers use. Crossing that boundary is
recorded, with the measured cost and the condition that revives each debt, as
`boundary:system-clock-world-point` in
the [tech-debt ledger](../../future/tech-debt/ledger.md).

Parent: [base library](../docs/base.md).
