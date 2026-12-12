# Sidebar offline presentation

In visual review #3775, the user removed the execution label from the
conversation header. Runner reachability shares the existing sidebar bar
so it stays next to the affected agent without taking space from its label.

Red takes precedence over orange during an outage. Reading and recovery keep
their existing seen-state behavior, so after recovery the bar reflects the
current unread or question state. A delay while the runner is reachable
continues to use the loading ring inside the timeline.

[Previous presentation decision](simplify-node-timeline-status.md)
