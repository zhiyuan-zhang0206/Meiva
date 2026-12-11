# Machine alerts during operator pause

The runner liveness loop already skips paused machines. A machine may still
send infrastructure metrics while paused, and Grafana can retain firing
instances from its evaluation window. The gateway filters machine-scoped
instances at count and inbox delivery time using the live roster pause latch.
Grafana still owns evaluation, status and history. This lets a resume take
effect on the next count or delivery without creating a silence to reconcile.
