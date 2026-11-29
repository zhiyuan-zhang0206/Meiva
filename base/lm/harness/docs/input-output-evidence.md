# Input-owned output evidence

The [evidence package](../session/evidence/) reads provider records for one persisted
input attempt. The caller supplies the record selected for the attempt's
binding, including session and process generation, and a byte budget. The
reader accepts complete JSONL rows from a stable regular file. Partial lines,
I/O failures, source changes and exhausted budgets yield indeterminate evidence.
The first slice reads plain files from byte zero within the supplied cap.

The three output results are `ConfirmedOutput` with its parent fact key,
`AbsentInSealedSegment` with its closed cut, and `Indeterminate` with a reason.
The first two carry the strong binding and the input anchor. Nonempty assistant
text and tool calls count as output. Reasoning and tool results alone do not
count. The comparison runs against the existing projection-based scanner in
[the claim tests](../../../../agent/tests/claim/test_output_evidence.py).

- **Codex** checks the thread header and the native user item echo of the
  attempt's client key. A supplied submit receipt must name that same turn and
  item. A parent start and matching terminal event delimit the segment. A
  second input in the same turn leaves its causal spans unresolved.
- **Claude Code** checks the provider UUID in the session and walks the explicit
  parent links from that input to the terminating assistant message. An empty
  output span needs the next independent input linked to its terminal row,
  because Claude can record several blocks with the same stop reason. A queued
  command attachment identifies delivery while leaving the shared turn's output
  ownership unresolved. Sidechain records are outside the parent chain.
- **Antigravity** takes an independent transport receipt for a single parent
  planner segment. It checks the original attempt and binding, the input and
  cut boundaries, and the digest of the sealed bytes. Text, offsets and
  provenance-free ledger bindings provide heuristic candidates. The queue
  reader separately checks an exact message payload and the conversation's read
  index. Queue identity can establish delivery or support adoption. Output
  ownership requires the independent planner receipt.

A persisted-undelivered result supplies the original attempt for adoption.
The continuation model validates an ordered, frozen cohort, a distinct stdin
attempt and key, a timezone-aware deadline, and the final recheck seal. The
derived key is stable for the same ordered attempt IDs across lease changes.
Dispatch, durable state transitions and settlement belong to the Host. The
evidence readers perform no provider or database writes.
