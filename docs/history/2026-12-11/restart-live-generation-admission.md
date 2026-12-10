# Admit a restart before stopping the live root

On December 11, two gateway restarts stopped services before start refused the
requested generation. One changed a launch input in `.env`. The other selected only
`pg-backup` on a host serving the full roster
([issue #9636](https://github.com/zhiyuan-zhang0206/Meiva/issues/9636)).

The operator now chooses a separate stop and start to change generations. We moved
the existing admission check ahead of the stop and kept the start-time check so it
can still catch changes after preflight. Checking only after the stop could strand
the gateway even though admission had enough information to refuse while it served.

## Review update

[Post-stop admission and launch inputs](restart-post-stop-admission.md) replaces the
separate-stop requirement with a check against the root the stop plan leaves behind.
