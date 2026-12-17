# meiva:note
# Schedule-supervision timing — one lattice family.
#
# `scripts.rules.owners.clock_lattice` treats this module as a family module, so
# lattice vocabulary may live here and only here.

from __future__ import annotations

# meiva:note
# How far past a resident schedule's own `alive_by` the manager waits before it calls the
# round late. It absorbs the retired gateway manager's five-second reconcile poll plus one
# late wake-up -- never a whole round.
# The writer knows how long its own round may take and states that in `alive_by`, so widening
# this constant would only hide slow rounds behind a bigger number instead of making the
# schedule declare them.
SCHEDULE_PROGRESS_SKEW_S = 60.0

# meiva:note
# What a resident loop promises before it has measured a round of its own. The first beat says only
# "the next round starts at once and will be reported within this budget"; every later beat replaces
# it with the slowest round the loop has actually taken, so no schedule has to declare a number a
# reader must then trust. Five minutes keeps a long first round -- a daily job that happens to fire
# on the same restart that launched the loop -- from reporting itself late, while a process that
# died before its second beat is still named inside the hour.
SCHEDULE_FIRST_ROUND_BUDGET_S = 5 * 60

# meiva:note
# How long after a session starts its runner record may still name the process that was killed to
# make room for it. The manager reaps a runner with a forced kill, so that process never clears its
# own record -- by design, "a record left behind is the process that did not say goodbye". A new
# runner writes its record within about two seconds of the session starting (measured 2026-11-06:
# session at 11:10:31.754, run row at 11:10:33). A minute is generous for a loaded host and still
# names a runner that never came up: past it, a record naming a gone pid is the death it looks
# like, so a session whose runner never started is not accepted forever.
SCHEDULE_LAUNCH_GRACE_S = 60.0
