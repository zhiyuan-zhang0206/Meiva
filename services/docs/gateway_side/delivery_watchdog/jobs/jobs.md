# Delivery watchdog jobs

One resident loop reports stale pending messages for idle owners and retires
stale claims. Historical abandoned inbound rows retain their content when the
sweep closes them. A running turn can legitimately have pending work behind it.
The home runner discovers work through inbox polling and claims inputs under
the runtime owner lock.
