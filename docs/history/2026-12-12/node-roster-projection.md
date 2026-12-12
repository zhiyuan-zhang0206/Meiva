# Keep roster coverage separate from reachability

The node read path assembled the existing roster response from a single
authorized snapshot. Request-time fan-out to each peer or agent database would
make an isolated node's roster depend on the unavailable services. Retaining
the last projected state lets the node answer while a peer is disconnected.
Current authorization and verified placement still govern which retained cards
a request can see. A handoff invalidates the old owner's card until the current
owner supplies one. An absent snapshot has unknown coverage even when its
owner is reachable. A successful probe leaves the projection watermark alone.

The initial control used complete node snapshots. It retained the previous
snapshot on a duplicate or delayed delivery and treated different data at one
watermark as a conflict. The source has to validate grants and placement and
establish replay and catch-up semantics before handing a snapshot to the read
path. The timeline change stream continues to own its resume cursor.

The publication producer supplies the manual unread marker and unread-delivery
state on the card from the same authorized owner database snapshot. Unread
means a visible publication after the seen cursor. A cursor bound can include
rows with no visible publication and serves to validate seen commands. The
roster consumes both projected values directly. A partition keeps the previous
authorized snapshot, including its manual marker.
The node read path returns the canonical agent UUID for mutations. The initial
browser roster still needs an unambiguous integer display alias for a card.

The integration control used in-process snapshots for two nodes. The remaining
sources are the verified directory and placement stream with current read
grants, the peer projection stream and reachability observations, and the
owner's commit-backed publication read with visibility-aware presence. The gateway uses its existing reader
until node composition supplies those sources.

The review found two admission invariants. A placed card must carry the same
canonical UUIDv7 as its verified placement before it can enter a snapshot.
Roster assembly retains the supplied UUID and checks it against that binding.
A node watermark must satisfy the roster cursor's sequence bounds before it
can supersede an accepted snapshot. Rejecting a bad snapshot preserves the
prior authorized data, independently of the node's reachability observation.

The directory keeps its established card contract. The roster owns its
agent UUID and manual unread fields, while both read paths use the same
scalar card projection. This keeps directory clients independent of
the additional roster facts.
