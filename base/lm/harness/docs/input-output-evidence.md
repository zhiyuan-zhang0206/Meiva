# Input-owned output evidence

The [evidence package](../session/evidence/) reads provider records for one persisted
input attempt. The caller supplies the record selected for the attempt's
binding, including session and process generation, and a byte budget. The
reader accepts complete JSONL rows from a stable regular file. Partial lines,
I/O failures, source changes and exhausted budgets yield indeterminate evidence.
The scan starts at byte zero. For cold Codex rollouts the cap applies to both
the archive and its size-pledged Zstd frame after decoding. Fact offsets are
measured in decoded bytes.

The three output results are `ConfirmedOutput` with its parent fact key,
`AbsentInSealedSegment` with its closed cut, and `Indeterminate` with a reason.
The first two carry the strong binding and the input anchor. Nonempty assistant
text and tool calls count as output. Reasoning and tool results alone do not
count. The comparison runs against the existing projection-based scanner in
[the claim tests](../../../../agent/tests/claim/test_output_evidence.py).

- **Codex** checks the thread header and the native user item echo of the
  attempt's client key. Explicit payload thread IDs must agree with the
  binding. A supplied submit receipt must name that same turn and
  item. A parent start proves the turn identity. Same-turn command completions
  may arrive after its terminal event and still provide output evidence. An
  empty result needs a terminal event followed by a persisted independent
  parent-turn start. The scan checks the whole snapshot, including same-turn
  command completions after that cut. An unresolved terminal summary prevents
  absence. Raw tool results in the remaining snapshot require a matching raw
  call of the same type and call ID, including results appended after the cut.
  Another turn's start or child lineage must establish why its events are
  outside this input's span. A second input in the same turn leaves its causal
  spans unresolved.
- **Claude Code** checks the provider UUID in the session and walks the explicit
  parent links from that input to the terminating assistant message. Every
  row on the chain must extend its current tip, and native block indices for
  each indexed message must run consecutively from zero. An automatic
  compaction can bridge an open turn when its logical parent is the current
  tip, its physical parent is null, and the same-session chain carries one
  transcript-only compact summary before output resumes. A bridged turn needs
  observed output and a native assistant `end_turn`. An empty result in an
  uncompacted turn needs a distinct successor input descending from the final
  message block. The scan checks later rows for references to the earlier
  parent chain or message IDs, so interleaved blocks leave the verdict
  indeterminate. A queued command attachment identifies delivery while leaving
  the shared turn's output ownership unresolved. Sidechain records are outside
  the parent chain. An `isolation-latch` row carries only `type`, the bound
  canonical `sessionId`, and `side` set to `connectors` or `web`. This metadata
  leaves the chain unchanged wherever it appears, and the assistant must still
  record the native closing block.
- **Antigravity** reports heuristic input candidates from the transcript. The
  current transport lacks a verifiable chain from the attempt and generation to
  a continuous, uniquely owned planner span and its closed cut. A caller
  receipt with offsets and a digest therefore leaves delivery unknown and
  output indeterminate. The queue reader scans every candidate in the session
  and checks the read index in the same stable snapshot. The scanning cap
  covers directory entry names and file bytes. A unique exact key can establish
  queue delivery or support adoption when the user envelope names the target
  session and the message UUID matches the queue filename and handle. Duplicate
  keys, incomplete scans and
  inconsistent snapshots defer adoption.

The Claude reader also returns where its evidence sits
([turn record](../claude/transcript/output_evidence.py)): the input row, the output
row or the closing row, each named by byte offset in the CLI's record file, and
`record_end`, the end of the last complete row of the same one read. A later or
resumed read of the same record keeps the offsets of earlier rows. Rows of an
earlier turn that appear after its successor input, and a trailing half row,
leave the verdict indeterminate.

The Claude turn record opens only the file the trusted binding names: the
Claude home, the workspace and the session give
`<home>/projects/<workspace slug>/<session>.jsonl`. The Claude home may itself
be an alias (it is resolved once, as the authorized root); below it nothing may
be a link. The project directory and the record file are opened one component
at a time relative to the descriptor of the directory above, with
`O_NOFOLLOW`, so a link at either level fails the open, and the open of the
record does not block on a FIFO. The descriptor must be a regular file before
any byte is read. The bytes, the device and inode, and the digest of every byte
up to each named row's end come from that one descriptor. A record under
another name or project is never read. A `RecordLocator` is bound only from that
record (`bind_locator`); a reference the record did not name binds nothing.
Reading back rejects a corrupt range before any read, and reads only the bytes up to
the row's end, so later appends, a half tail row or a long tail neither evict the
row nor change the answer, after it names the same path (another is
`wrong_record`, with no open) through the same descriptor-relative open. A shorter file is `truncated`; another file at the
path, or other bytes before the row's end, is `replaced`; a row of another
session is `wrong_record`. A miss carries no text. The inode identifies the file
on this machine only; rebinding after a move to another machine is a trusted
importer's decision, not this reader's.

A persisted-undelivered result supplies the original attempt for adoption.
The continuation model validates an ordered, frozen cohort, a distinct stdin
attempt and key, a timezone-aware deadline, a legal state, and the final recheck seal. The
derived key is stable for the same ordered attempt IDs across lease changes.
Dispatch, durable state transitions and settlement belong to the Host. The
evidence readers perform no provider or database writes.
