# An external CLI's calls are booked from its record, not from its turns

## Context

Taking the usage of a Claude Code, Codex or Antigravity turn from the evidence of the completed
turn leaves calls without a ledger row in three groups:

- Interrupted and failed turns.
- Sub-agents, whose calls are in files the turn evidence does not include. This can be the largest group.
- Calls between turns: a turn the CLI starts itself and the Host does not record, and compactions.

The files have what is needed. All three CLIs write the token counts of each call with an id or a fixed
position, whatever becomes of the turn.

## Decision

- The rule is the one for the [Meiva Harness](2026-12-23-model-calls-are-booked-when-they-finish.md): one
  call, one id, booked when it is seen, whatever its turn ends in.
- The Host reads the calls of a session and its sub-agents straight from the record files, each file from
  where the last read ended. Turn evidence and the projection carry no usage.
- The same holds for sessions that a person's own client runs. The External Bridge only says where that
  client keeps its records.
- `turn_inbox_id` is 0 on these rows. Nothing reads it, and a call of a sub-agent or of a turn the CLI
  started has no inbox message.
- A row is replaced only by one with more output tokens: Claude Code writes a message's first row before
  its reply is complete.
- The Host books calls from this change on. Older missed calls are added by
  `python -m meiva_meta_harness.deploy_tools.usage_backfill`, once per Host, each at the time it was made.
  The command also drops rows that two Agents hold and fills in prices that were never set. The three
  are separate switches, because each changes past figures and can be approved alone. Without a switch
  it only reads; before a write it saves the database and the SQL that restores the ledger.
- Of a call that two Agents hold, the Agent with a turn in its session keeps the row. The other can get it from
  a startup scan that takes a stranger's session for its own.
- A model without a published price has no cost. The report says so and does not count it as $0.

## Alternatives rejected

- **Also book interrupted and failed turns.** It leaves the sub-agents and the calls between turns, and
  still depends on the Host recognizing the turn.
- **Take the totals the CLI reports** (Claude Code's `result`, Codex's `token_count`). They have no call id,
  so a second reading counts twice, and an interrupted turn has none.
- **Let the Host book the older calls when it first starts with this version.** It changes past
  figures without anyone having seen by how much.
- **Keep a reader in the External Bridge that sends the calls to the Host.** That is a second reader for the
  same files, and it had already fallen behind: it read no sub-agents and no Antigravity compactions.
- **Remember the read positions in the database.** A new Host process reads the files once from the start,
  which takes seconds, and the call ids make that harmless.

## Consequences

- The ledger shows an external call while its turn is still running.
- The figures of an Agent that uses sub-agents rise, possibly to several times the earlier cost.
- The backfill starts at the first day a Host ran external turns. The Postgres ledger it
  replaced counted the earlier calls.
