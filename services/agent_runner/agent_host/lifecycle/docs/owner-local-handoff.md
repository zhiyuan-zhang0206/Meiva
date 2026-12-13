# Owner-local handoff

The operator drives a planned handoff between enrolled nodes. Both nodes use
the same signed membership root and their own Ed25519 signing key. The source
permanently gives up its current epoch only after the target commits a frozen
copy and signs an acknowledgement. The target activates only with the signed
next placement. Retrying any completed phase uses the original operation key
and signed artifacts.

## Prepare

- Select a canonical UUIDv7, the current owner, the target, and one unique
  operation key. Keep the same keys and membership throughout the operation.
- Verify the source is using the owner-local writer and the destination is
  configured to use the copied workspace and provider records. The receiver
  supports an absent database or a pure route database on the same placement
  prefix. A direct return from the current owner to its predecessor can
  replace that predecessor's relinquished copy when the snapshot carries the
  prior acknowledged cut. Other existing local state stops the operation.
- Identify the complete workspace and per-agent provider trees using the
  provider's own record and resume paths. Check any absolute paths embedded in
  recorded sessions and worktrees are usable on the destination. The phase
  driver verifies content at operator-supplied roots. It does not discover
  companion provider storage, relocate provider configuration, or rewrite
  workspace references. A native agent can use an empty provider directory.
- Pause old scheduling and launcher entry points for the agent. Allow current
  work to reach a durable stop. Stop and keep stopped any process that can
  write its workspace, provider tree, or delegated schedule actions. The
  SQLite writer's freeze also prevents new owner-local inbox, turn and
  schedule admission. A known running provider, turn or schedule process
  blocks export. Preserve uncertain work for reconciliation.
- Hold the node homes, outgoing database and supplied file trees under
  operator control for the operation. Use the supported Python/SQLite build
  on both hosts. Source and target keep separate workspace, provider, and
  platform state trees.

## Run the phases

The command below holds the same exclusive home lock as agent-host. Run it
while agent-host is stopped on the corresponding node. Invoke the matching
node command with that node's home, name and the same private key file used
by the owner runtime. The file holds the lowercase hexadecimal key and must
be inside the node home with owner-only permissions.
The operator key and genesis digest are the pinned public values used to
verify the committed membership already in `state/node.db`.

```bash
python -m services.agent_runner.agent_host.invocation.handoff \
  --home "$NODE_HOME" --cluster "$CLUSTER" --node "$NODE" \
  --operator-key "$OPERATOR_PUBKEY_HEX" --genesis "$GENESIS_DIGEST" \
  --signing-key-file "$NODE_SIGNING_KEY_FILE" --help
```

1. On the source run `freeze "$AGENT" "$OPERATION" "$TARGET"`. The local
   generation and transfer intent commit together.
2. Confirm the frozen agent is drained. On the source run
   `export "$AGENT" "$OPERATION" --drained --workspace "$SOURCE_WORKSPACE" --provider "$SOURCE_PROVIDER" > offer.json`.
   The source reads a pinned SQLite snapshot and writes
   `state/agents/$AGENT/handoff-<source-generation>.db` inside its home. This
   standalone file includes the committed WAL contents. Keep it with the
   offer until the handoff is verified.
3. Use an operator-controlled channel to copy that database, `offer.json` and
   both trees. Keep their relative filenames, permission modes, empty
   directories and bytes. Use self-contained Git trees, regular unshared
   files and directories. Git worktree registration files and symlinks require
   separate, verified relocation. Put the target trees at their configured paths while the
   target runtime is stopped. Run
   `stage offer.json incoming.db --workspace "$TARGET_WORKSPACE" --provider "$TARGET_PROVIDER" > ack.json`.
   This checks the offer and database, flushes the target trees, and commits a
   frozen database and the receipt. The ACK attests that durable stage.
   A database with an incomplete schedule read seal fails stage and activation.
4. On the source run `grant offer.json ack.json > grant.json`. The source
   checks the target's signature and commits relinquishment before returning
   the next signed placement. Keep the old database with that committed
   relinquishment. It supplies redirects and retries.
5. On the target run
   `activate offer.json grant.json --workspace "$TARGET_WORKSPACE" --provider "$TARGET_PROVIDER"`.
   Read back its new placement and start the target runtime with the verified
   paths. Announce the verified full placement chain through the existing node
   routing mechanism. Verify an old-key inbox replay, a new delivery, and the
   schedule claim dispositions. Definitions, cursors and provider bindings
   stored outside the agent database need their own verified migration.
   The target commits any seeded Agent schedule read scope with the new
   placement and preserves prior occurrence evidence. Configure the same
   signed legacy alias on the target for cluster SDK reads. Reconcile an
   unresolved cursor from the previous generation before exposing that
   schedule's live status.

The same phases are available through `OwnerHandoff(writes, sign)` for an
already mounted owner daemon. It uses the existing owner writer's gate. Pass
a drain callback to `export` that checks the turn executor, provider processes
and delegated schedules. The callback may use the owner gate. Stage and
activation require exclusive control of the staged files and the same
coordination with the runtime as the offline command.

## Recover interrupted work

Run the same phase again with the same operation key and evidence. A lost
offer can be recovered by rerunning export. A lost ACK can be recovered after
a durable stage even if the incoming file has already been removed. A lost
grant is reconstructed from the source's committed placement chain. If the
target trees changed before activation, restore the verified target copy and
retry activation. A stage with validation or flush failures emits no ACK.
The source stays frozen through failures before grant. This driver resumes that
operation and provides no abort transition. After grant, recover forward at
the target and retain the former owner's database as a fence. Disk loss,
restoring an older image and recovering a removed signing key require separate
operator recovery.
