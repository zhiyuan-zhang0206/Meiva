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
