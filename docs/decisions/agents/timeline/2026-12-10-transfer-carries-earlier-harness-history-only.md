# A transfer carries an earlier harness's history, not its resume state

Narrows the transfer step of
[a harness switch keeps the session records](../graph/2026-11-12-harness-switch-keeps-session-records.md)
("moving an agent carries every record whose CLI transcript could be collected").

Builds on [one agent's timeline stays continuous across a harness switch](2026-11-25-continuous-timeline-across-harness-switch.md).

## Context

`meiva agents transfer` packed every harness session record of the agent, whole, into one bundle
held in memory. An agent that once ran on Antigravity kept that session (brain tree 303 MB plus the
conversation database 276 MB) and could no longer be moved: the stream was 820 MB against a 280 MB
ceiling (#9625). Only the session of the harness the agent is on now is resumed on the target; the
rest is an earlier epoch.

## Decision

- The session of the current harness (`agents_meta.harness`) moves whole, as before.
- Any other harness's session moves as `history_only`: the one record file the timeline reads for
  that epoch (Antigravity `brain/<id>/.system_generated/logs/*`, the Claude Code transcript, the
  Codex rollout). It is restored without a registry record.
- Its registry record and resume state stay on the source, and the harness is named in
  `harnesses_not_transferred`.
- A refusal for stream size lists the parts of the stream: the workspace tar and each harness's
  files.

## Consequences

- `timeline --epoch previous` reads the same record file on the target as it did on the source, so a
  transfer does not cut the history before a switch. Epoch bodies are read from that file by
  position, and the file's workspace paths are rewritten on restore exactly as for a whole session,
  as before.
- Switching back to an earlier harness on the target starts a fresh session instead of resuming:
  the resume state did not come along and a pointer to it would resume nothing. Transferring the
  agent back to the source resumes the old session there, which its record still points to.
- The bundle format gains `history_only`; machines on either side of the change must run the same
  release.

## Alternatives rejected

- **Skip earlier sessions entirely.** The timeline reader skips an epoch whose record is missing, so
  the transfer would silently cut the history before the switch.
- **Archive the earlier session separately and migrate it on demand.** Another transfer path and
  another place for the history to be, for state the target cannot use without a resume.
- **Raise the byte ceiling.** The bundle is held in memory at the gateway and at both runners; the
  ceiling bounds what the cluster can move, and an unused session should not spend it.


The binding-based transfer for indexed history is recorded in
[historical bindings move with their records](../../../history/2026-12-11/record-transfer/transfer-historical-record-bindings.md).
