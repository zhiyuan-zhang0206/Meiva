# Stopped-too-long signal

Each liveness pass reads the machines table for a host whose announced `meiva
stop` (`stopped_at`) is older than `MACHINE_STOPPED_TOO_LONG_S` (20 minutes — a
four-host sequential restart measured 14 on 2026-10-20) with no
`maintenance_until` still ahead, and emits one `machine_stopped_too_long` event
per such host. The host log records the event with `stopped_for_s`.

The check covers hosts with an announced stop. It skips paused and staging
hosts and defers reporting until a declared maintenance window expires.
