# Derive Agent workspaces from their UUIDs

We removed the configurable workspace path because it repeated placement
information already known to the Host. The duplicate let an alias or a
configuration change redirect new I/O while an external harness still held
its original directory and session binding. A Host or Bridge Agent now gets its
directory from the Meiva home and its UUID. Cloud Agents have no local workspace.

A separate offline migration owns the move. The stopped Host must hold a v13
registry. Take a consistent backup of the database before preparing the new
release. Shut down processes that can write to the affected workspaces and
provider projects, including scheduled subprocesses. Then run the module
`mmhr.agent_host.invocation.host_runtime.registry.workspace_migration` with the
absolute Host, Meiva, and account homes. Use dry run to inspect directories,
orphan names, and any schedule scripts that refer to an old path. Update enabled
affected scripts before apply. The command uses only registry rows to assign
workspace ownership, and leaves unregistered numeric directories for separate
review.

The journal is written before the first rename. It records directory identities
and previous file contents so an interrupted operation can be repeated or
reversed on v13. Apply updates registry paths last. Verify checks the result with
the Host still stopped. The v14 upgrade checks every non-Cloud registry path
against the canonical directory before removing the old field. After the version
upgrade, rollback also requires restoring the matching v13 DB backup. Preserve
any newly accepted writes before using that backup.

With an isolated synthetic conversation, Antigravity ACP 1.6.5 accepted the
same session ID at the renamed directory and used the new cwd through a second
cold start. Its summary still included the old path. Claude Code 2.1.358
appended to the same transcript with the Claude project moved to the new slug.
Codex 0.180.0 updated its thread's cwd and retained the historical rollout bytes.
Preserve those bytes so consumers can still find their offsets. Before moving
entries, make sure Codex history that would otherwise depend on an old rollout
cwd for discovery has been projected. The migration updates Meiva's binding cwd
without editing provider transcripts or indexes.
