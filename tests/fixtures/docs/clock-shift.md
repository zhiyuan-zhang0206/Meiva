# Clock-shift lane

`pytest --clock-at=<WHEN>` runs a test population with the wall clock moved, so a behaviour that
depends on the time of day shows up before it reaches `main` instead of when the clock gets there.
On 2026-12-04 a change to the user message path inserted an extra note between 00:00 and 06:00 in
the default zone (America/Los_Angeles). Its pull request ran at 15:41 Beijing time and was green;
at 16:00 (00:00 in Los Angeles) seven of eight backend shards and one end-to-end case went red.

## Options

`tests/fixtures/clock_shift.py` registers three options in the root conftest:

- `--clock-at=WHEN` starts `time_machine` at the resolved instant with the clock ticking (monotonic
  time is untouched, so timeouts and backoff behave). `WHEN` is an ISO instant with a zone,
  `next:<ZONE>@HH:MM` (the next local time after the real now, e.g. `next:America/Los_Angeles@00:30`),
  or `in:<N>h` (N hours ahead of the real now).
- `--clock-baseline=FILE` makes the run pass when every failure is listed in FILE (one node id per
  line, `#` comments). A failure outside the file fails the run and is printed as `NEW <node id>`; a
  listed test that now passes is printed as `FIXED (delete it from the baseline)`.
- `--clock-report=FILE` writes the node ids that failed, in the baseline's own format.

## Why a baseline

Only the Python clock moves. PostgreSQL, file timestamps and child processes keep real time, so some
tests fail only because rows stamped by the database now look older or newer than the shifted Python
"now". The failures grow with the distance between the two clocks, so the baseline is recorded at the
largest distance the pull-request step can have (`in:24h`) and the step runs at the next Los Angeles
00:30, which is at most 24 hours ahead. `tests/clock_shift_baseline.txt` is a ratchet: it may only
shrink. Each entry is either a test that really depends on the current time or one that mixes the
two clocks; both are to be rewritten to take an injected `Clock` (`base/clock`) and then deleted from
the file.

## Where it runs

`.github/workflows/ci.yml` repeats, inside the jobs that already ran a pull request's backend tests
(`backend-static-tests`, `backend shard`, `backend-selected`), the same population under
`--clock-at=next:America/Los_Angeles@00:30 --clock-baseline=tests/clock_shift_baseline.txt`. A pull
request therefore gets the same selection as its normal run (the full suite or the selected subset),
and the failures of each job are uploaded as `clock-shift-failed-*` or inside `test-results-*`
artifacts. To regenerate the baseline, run the step with `--clock-at=in:24h`, no `--clock-baseline`,
and merge the uploaded reports (`sort -u`).
