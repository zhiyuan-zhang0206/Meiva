# Group API contracts by dependency direction

Shared contracts had accumulated at one package door. That made every new
cross-layer type a candidate for another sibling export. Grouping contracts by
owner keeps the entry points bounded and makes their dependency direction
explicit. Runtime values are shared by both harness and conversation contracts.
Host-facing capabilities and transports build on those contracts.

Using a single re-export module would hide the defining modules from callers
without improving those boundaries. Move definitions and update callers in one
change so each import resolves to its owning module. The export budget applies
at each package boundary. Wire names, payloads and validation use the same
definitions after the move.

## Peer activity collection

The Host read and the Self-Evolution planner share the same peer activity facts
so the planner can use the existing per-Host activity cut. Each Host classifies
its own projected records, keeping bodies, tool arguments, and attachments on the
owning Host. The coordinator uses IDs to match delivery evidence and select
reproducible audit samples.

The receiver's work and the sender's reason for a message use separate
denominators. A usable handoff can receive only a private acknowledgement, and a
routine update may prompt real work. The initial method retains unresolved
outcomes, distinguishes exact ledger links from time estimates, and reevaluates
the previous batch's last minute as it matures. The existing trigger determines
when to export these diagnostics.

The continuation rate uses mature, observable sender traces. A projected tool
call may cover several seconds and several SDK sends, so the diagnostic keeps
each SDK call's identity and the outer tool's time interval. A receipt matched
to a send tool can confirm an effect. A receipt matched only to an active turn
supplies a separate time-estimated continuation rate. Unmatched and incomplete
traces remain visible as coverage gaps.
