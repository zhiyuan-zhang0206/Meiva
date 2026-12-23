# Examples, anti-patterns, and source notes

Read this reference only for the task or mode selected by the skill entrypoint.
Run command examples from the original skill directory unless they specify
another working directory.

## Anti-Patterns

- **The suppressed batch**:wrapping a batch write in `contextlib.suppress(Exception)` / an empty catch — one bad row rolls back the whole batch with zero trace. → alternative: isolate per-row failures with counters + logs, and let unknown errors crash.
- **The lying counter**:a drop counter that lives inside the suppressed block and never increments — "0 dropped" becomes false assurance. → alternative: increment at the point of failure, outside the suppression; prove it with a regression test.
- **The endless silent retry**:a retry loop that swallows the error and never reports give-up — each retry amplifies load while hiding the cause. → alternative: bounded retries, attempt counters, a logged give-up, and an alert on give-up rate.
- **The theatrical health check**:a liveness flag or PING that never exercises the real path — `is_connected=True` on a dead transport. → alternative: health checks do a real round trip through the actual resource and data path.
- **The un-attributable warning**:a log line with no source id, no context, and no owner — hundreds of copies of a message nobody can locate. → alternative: correlation id + component + bounded inputs, and a rule that unknown-source warnings are themselves filed as debt.
- **Monitoring the process, not the work**:checking "thread alive / process up" while the queue silently drains to zero. → alternative: watch the work product — rows written, events delivered, queue depth — and alarm on absence.

## Sources

- Google SRE Book, Chapter 6 "Monitoring Distributed Systems" — the four golden signals (latency, traffic, errors, saturation); monitoring must answer "is it working, and why not".
- addyosmani/agent-skills — production-grade observability skill (ecosystem benchmark).
- Thomas & Hunt, *The Pragmatic Programmer* — the six iron laws of debugging; Tip 62 "don't program by coincidence". See `../../../references/03-pragmatic-programmer.md` §4.2.
- Ousterhout, *A Philosophy of Software Design* — complexity accumulates invisibly (§1.4); the most expensive failures are the ones you cannot see. See `../../../references/01-philosophy-of-software-design.md`.
