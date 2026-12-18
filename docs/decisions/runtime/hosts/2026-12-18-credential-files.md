# Host credentials: 0600 files in `<host home>/credentials/`

## Context

[The host configuration topology](2026-12-18-host-config-topology.md) gives secrets one
authority: 0600 credential files owned by the host. An inventory of the four production hosts on
2026-12-18 found only **one** secret that reached a consumer: `CLAUDE_CODE_OAUTH_TOKEN` in
macmini's host LaunchAgent `EnvironmentVariables`. The host passes it to Claude Code sessions
through its harness allowlist.

- **The legacy `~/.meiva/.env` reaches no service.** The host never loads it, so the provider
  keys, tokens and retired settings in that file on every host reach none. Its remaining readers
  are processes in an operator's shell.
- **Native agents bind no model.** Those that take their model credential "from the runner" bind
  none today. The source they read is always empty: no host passes the managed-credentials flag
  or a launcher profile.

The private files already in the host home (`host-local.token`, `cluster-peer.token`,
`node-key.hex`) give the pattern: a fixed name in the home, read by `_read_private_file` in
`services/agent_runner/agent_host/invocation/host_runtime/config.py`. `host.json` names them only
when they differ from that convention (`derived_bootstrap`).

## Decision

- **A migration preserves behavior.** It moves the one delivered secret and turns nothing on.
  Provider keys are not migrated, and neither is the OAuth token in macbook-air's legacy `.env`.
  Delivering a credential that is not delivered today is a separate, explicit operator step.
- **Layout by convention.** Credentials live in `<host home>/credentials/`. The directory is mode
  0700 and owned by the host user. It holds one file per credential, named after its variable,
  owned by the host user with mode 0600. The file holds the value and one trailing newline. The
  `host.json` schema does not change.

  A credential is delivered when its file exists. There is no switch and no per-agent flag.
- **A closed set of names.** The set is `CLAUDE_CODE_OAUTH_TOKEN` plus the `key_env` of every
  built-in chat provider, derived from the providers' static declarations. No home or catalog
  build is needed.

  The host reads the directory once at start, before it takes the instance lock. It refuses to
  start if any of these holds:
  - a file has an unknown name;
  - a file is a symlink, not regular, empty, over 4 KiB, not exactly 0600, or not owned by the
    host user;
  - a value carries a newline other than the trailing one;
  - the directory is not 0700;
  - a credential name is set in the host's own launch environment. That means an unmigrated
    plist is running a release that no longer reads it.
- **One reader.** Only the host reads credential files, and it translates each one for a child it
  launches:
  - the OAuth token goes into a Claude Code CLI's environment, exactly as the plist value does
    today;
  - a provider key becomes the model credential of a Native agent that takes its credential from
    the runner. No such file is written by the migration.

  No other process receives a credential.
- **One migration.** The cutover runs it on the target, under the staged release. It writes
  `credentials/CLAUDE_CODE_OAUTH_TOKEN` from the installed host plist. The re-rendered host plist
  drops the credential names. After a healthy start, the cutover moves `~/.meiva/.env` and its
  `.env.*` siblings into the cutover's backup directory (0700). Nothing is deleted.

## Alternatives rejected

- **A per-name map in `host.json`.** It is a second source for what the directory already says.
  It needs an expand release, a `NodeConfig` change and a deploy preflight. A rolled-back release
  would refuse the unknown key, which is how a failed cutover breaks a host.
- **A `credentials_dir` field in `host.json`.** No host needs a different directory.
- **Migrating every secret in a reader's vocabulary.** It would start provider calls and a
  different Claude login on hosts that make neither today.
- **One `credentials.env` file.** It brings back a dotenv parser and an override plane.
- **Credentials in `host.db`.** The host writes `host.db`, and secrets would land in its backups.
- **Keychain or encryption at rest.** Not portable. File mode bounds the threat on a single-user
  host.

## Consequences

- A rollback to a release older than this one after a successful cutover loses the token source.
  That release reads the plist, and the new plist no longer carries the token. The fix is to
  restore the host plist from that cutover's backup and reload the host. The runbook names the
  step.
- Operator scripts that read provider keys from `~/.meiva/.env` need the operator to export them.
- Rotation means editing the file and restarting the host. Nothing watches the file.
