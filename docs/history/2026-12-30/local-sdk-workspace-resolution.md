# Resolve local SDK paths without the Host socket

The UUID directory convention gives the SDK the same workspace as the Host
from the Meiva home and Agent identity. File reads, personal memory and
private skills need that path even when the Host socket is restarting.
The identity RPC still verifies the calling process for Agent and alias
queries. The Host admits operations using its registered process ancestry
and active Agent or schedule slot.

An external harness tool inherits the Agent UUID for local paths and an
explicit launch fact for its process type. It keeps the external harness's
help and lifecycle gates and can discover private skills without an SDK
connection. A standalone script that carries an Agent UUID uses the launched
SDK context. An actor-only schedule has no Agent workspace.
