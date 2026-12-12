# Publication commands and owner reads at the Node gateway

A browser keeps the UUID supplied by the authorized roster for the feed and
for read-state commands. The same cursor must address the same delivery when
the browser advances it. The ingress signs against the committed placement.
A local owner can return the applied result immediately. A remote write needs
durable acceptance at the ingress and a separate acknowledgement from the owner
after commit. Retrying after a lost response uses the original operation key.

Private feed queries stay on the authorized local owner until the peer channel
can authenticate the receiving connection's node identity for a read response.
A signed request alone is insufficient because a third party can replay it on a
different connection. A Node without a local owner reports the feed unavailable.
The existing PostgreSQL application still owns its independent delivery path
until the data plane changes.

The isolated two-database HTTP test exercises a lost acknowledgement with the
owner result already committed. The receiver replays the same result, and the
ingress clears pending only after verifying the acknowledgement.

The ingress uses one durable intent record for both local and remote submissions.
A local submission stages the owner change and records the intent before allowing
the owner transaction to commit. It signs and settles the result only after
that commit. This ordering lets a pending intent recover after a failure at
either database or at settlement. A local retry returns the owner's existing
result only after the intent settles. A remote retry retains the durable
acceptance and does not put a settled intent back in the pending queue.
