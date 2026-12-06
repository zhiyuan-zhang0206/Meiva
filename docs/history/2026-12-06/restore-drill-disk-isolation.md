# Keep the restore drill within its host I/O budget

The December 6 Ubuntu incident coupled a large restore and verification scan
with the production PostgreSQL, gateway, and Grafana on the same NVMe disk.
The approximately 9 GiB daily artifact was published at 03:08 CST. The user
systemd manager on that host accepts the scope's bandwidth properties but the
scope has no kernel `io.max`. Ubuntu delegates `pids`, `memory`, and `cpu` to
that user manager. Its NVMe uses the `none` scheduler, so the existing idle
I/O priority cannot give this workload a bandwidth ceiling.

Keep full recovery and the checkpoint reader check when a scope can enforce
the budget for the whole process tree. On the current host, use a paced
decrypt, archive listing, and restore of small recovery catalogs. Listing
alone would leave table recovery untested. Running the complete restore after
a successful listing would still produce the large writes and verification
scans that triggered the incident. The targeted result records why the
recovery evidence is narrower.

Delegating the controller on this host would involve restarting the user
manager and its services. We deferred that host change so it can be scheduled
separately from the code fix.
