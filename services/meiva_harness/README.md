# Meiva Harness (`meiva_harness`)

The Meiva Harness (MH) runs one Agent's Meiva loop in its own host child process. It is the
same harness contract as the external CLI harnesses: the host writes input frames on stdin,
reads result frames on stdout, and projects the record.

- **Launch spec.** The host writes a closed, private JSON spec (`launch_spec.py`) with the
  Agent identity, workspace, resolved settings and model credential file. The process reads
  no `.env` and opens neither `host.db` nor `agent.db`.
- **Agent Runtime Protocol.** `protocol.py` frames carry one JSON object per line:
  `input` and `interrupt` from the host; `accepted`, `result` and `error` back. Input frames
  carry already-shaped text, source, inbox/input ids, the shown label, open questions, opening
  notes and the standing-context facts.
- **Record.** The process owns `state/agents/<uuid>/meiva_harness.db`: checkpoints, blobs,
  writes and `consumed_inputs(input_uuid, inbox_id, input_key, …)`. The host reads it
  read-only for replies, usage and the redelivery record check.
- **Lifetime.** It starts on the first input frame, merges queued stdin inputs at the next
  model step, exits once the queue is drained, and stops a turn locally from an `interrupt`
  frame or its own stall guard.
- **Boundaries.** `tests/test_forbidden_imports.py` enforces that this package imports no host
  runtime module and no host/agent database store.
