# Validate state updates and fleet alias claims at their boundaries

An exec delta enters the graph ahead of snapshot validation. A string in an
integer field or a number in the working-directory field could reach a reducer
and be committed before the next snapshot read. Validate ordinary deltas
against the field declaration at entry, while preserving their original values
for the reducers. Attachment registrations, message deltas and turn-end
declarations retain their own boundary rules.

A Host preserves its settled aliases when offered an inconsistent peer table.
The claim path also needs to respect that decision. Treating a raw peer reply as
a successful assignment could hand back an alias the local Host resolves to
another Agent. Refuse an inconsistent claim and name the peer and pair so the
table can be reconciled explicitly.
