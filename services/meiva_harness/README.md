# Meiva Harness (`meiva_harness`)

The Meiva Harness (MH) runs one Agent's Meiva loop in its own host child process. It is the
same harness contract as the external CLI harnesses: the host writes input frames on stdin,
reads result frames on stdout, and projects the record.

- **Launch spec.** The host writes a closed, private JSON spec (`launch_spec.py`) with the
  Agent identity, workspace, resolved settings, the non-secret host env allowlist and launch
  facts, and the path of the host credentials file named by `host.json`. No secret is copied
  into the spec or a per-turn key file. The process reads no `.env` and opens neither `host.db`
  nor `agent.db`; it loads web keys and every catalog `ProviderKeys` alias from that credentials
  file, and exposes the same environment plus `MEIVA_HOST_SDK_SOCKET` to its context and exec
  children.
- **Agent Runtime Protocol.** `protocol.py` frames carry one JSON object per line:
  `input` and `interrupt` from the host; `accepted`, `result` and `error` back. Input frames
  carry already-shaped text, source, inbox/input ids, the shown label, open questions, opening
  notes and the standing-context facts.
- **Record.** The process owns `state/agents/<uuid>/meiva_harness.db`: checkpoints, blobs,
  writes and `consumed_inputs(input_uuid, inbox_id, input_key, …)`. Every checkpoint seal with
  a `CONSUME` verdict writes its consumed inputs, and final-seal validation treats a final
  interrupt/stall seal as interrupted, never as a completion proof. The host reads it read-only
  for replies, usage and the redelivery record check.
- **Lifetime.** It starts on the first input frame, merges queued stdin inputs at the next
  model step, exits once the queue is drained, and stops a turn locally from an `interrupt`
  frame, stdin EOF during a turn, or its configured no-progress stall guard. Frame parse or
  validation failures are fatal protocol errors (`ErrorFrame`, nonzero exit), never user
  interrupts.
- **Boundaries.** `tests/test_forbidden_imports.py` enforces that this package imports no host
  runtime module and no host/agent database store.
