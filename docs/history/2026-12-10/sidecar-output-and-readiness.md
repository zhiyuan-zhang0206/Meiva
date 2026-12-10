# Sidecar output and readiness

During [#9632](https://github.com/zhiyuan-zhang0206/Meiva/issues/9632),
the old native Loki log was empty. Ubuntu's root-owned unit log retained both
streams, including the Go runtime fatal error and stack from before the
replacement. We kept the supervisor's existing capture and rotation so
diagnostics remain on disk during an observability outage. Root now points
operators to that log when it observes an unexpected child exit.

Root stopped Loki's first replacement around 61 seconds into startup. It first
observed the next replacement ready around 121 seconds after launch. Loki gets
a three-minute startup budget for WAL replay and ingester ring warm-up, allowing
another minute beyond the observed recovery. A bounded per-service deadline
also lets root recover a process that stays alive and never becomes ready.
