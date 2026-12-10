# PgBouncer configuration activation

[Issue #9642](https://github.com/zhiyuan-zhang0206/Meiva/issues/9642)
found orphaned transactions retaining backend locks and xmin after a runner
stopped responding. The first proposed configuration change would have asked the
old pool to shut down before it applied the new idle-transaction timeout. The
isolated reproduction kept the old pool alive and refusing new connections after
the five-second wait, with the orphaned transaction still attached.

The release uses an acknowledged RELOAD for supported settings and retains a
fresh process for listener changes and credential revocation. Planned replacement
uses PgBouncer's reversible pause to prevent new backend assignments between the
idle check and shutdown. The old file stays in place until the old process exits.
The retained-root release path gets an explicit live activation because a healthy
ordinary restart can skip database preparation.

## Follow-up from native review

PgBouncer resumed on CancelRequest while psycopg kept waiting for the original
PAUSE response, retaining the convergence lock. The corrected wait closes the
dedicated query connection before it asks a second console session to resume.

A failed replacement can leave the endpoint unserved after the old process
exits. Convergence can relaunch the previous INI once after checking process
absence and old binds. Credential changes leave recovery under operator control
because restoring an old configuration could undo revocation.
