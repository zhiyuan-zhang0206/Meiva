# Node session continuity and managed permit provenance

Gateway restarts used to revoke browser access, making routine code updates
disruptive. Node gateways now retain each session's origin binding and hashed
cookie secret in local SQLite. Durable logout and expiry keep working after a
restart. The Origin checks used by existing browsers still protect writes.

Managed birth permits bind the operator's authorization to an enrolled node,
its key, the cluster and genesis, and a specific provider profile. The code
revision in a permit records the deployment at signing time. Treating that
revision as an authorization boundary required an offline operator signature
for every Owner update, including updates that left the profile intact.
Keeping the revision as signed provenance lets an existing permit accompany
an Owner update while preserving its identity, profile, and time constraints.
