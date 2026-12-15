# MetaHarness Node CLI and coordinated cutover

The legacy stand-down marker distinguishes a migrated host from one that still
uses the legacy gateway. The CLI keeps explicit connections first so operators
can address another Owner, even from a migrated host.

Ingress keeps its route and method allowlist while recognizing the full
canonical UUIDv7 namespace. Agent visibility and workspace authorization stay
with the Node Gateway and Owner. Direct API proxying avoids requiring a Web
process restart for a gateway-only routing change.

Fleet staging uses one source commit and a matching offline Web artifact.
The coordinator waits for all four hosts to stage successfully and arm their
cutover sessions before publishing one start time. The inventory can
name three launchd jobs sharing a release symlink or provide lifecycle commands
for hosts with other supervision. Rollback restores the previous release and
reuses the Apache config captured during staging.
