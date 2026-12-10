# Hosted inbox lock timeout and missing failure marker

[#9634](https://github.com/zhiyuan-zhang0206/Meiva/issues/9634) exposed a
failure during a second inbox reservation, after the first input was already
executing. On December 10, 2026 at 17:55 UTC, inbound 619591 was claimed at
17:55:18 and reached Claude Code. A reservation lock timeout at 17:55:33
aborted the active harness. The timeline recovered its opening, tool activity
and closing from the CLI record, with no reply or failure reason. The fatal
timestamp shown by the CLI was from the earlier 17:52 crash.

Retry at the reservation boundary. PostgreSQL aborts the timed-out reservation
transaction, so retrying can pick up the same pending head. Keeping the
foreground alive also preserves the work already executing inside the
harness. A new whole-turn attempt cannot safely repeat a delivered input.
The existing live Error marker can report an unexpected crash after the fatal
stamp and owner settlement have succeeded.

Production traces show flush timeouts and failed rollback attempts on runner
connections in the affected windows. The historical evidence lacks a
blocking backend PID and query. The transaction holding the owner row remains
unidentified.


The follow-up review required the failure to be visible when someone opens
the timeline after a crash. The existing live marker did not survive that
test. The runner now seals the existing execution fault fact with the
turn end when it has an observed opening. The gateway derives fixed user
copy from the reason code so exception text cannot leak into the timeline.


Independent review found that the external driver returned provider failures
as crashed outcomes and that provider work could arrive after the fault.
The fatal stamp is now the common durable boundary for both raised and
returned failures. The Gateway publishes a display position for late
provider work. Waiting for the file to finish would leave users without a
failure marker whenever the CLI failed before writing its final rows.


The CLI also reads past epochs after a harness switch. Browser-only
placement left that history in arrival order. The Gateway now orders
the page before returning it and gives each row a lexicographic display
key for merging pages. Cursor progress still follows arrival order.
