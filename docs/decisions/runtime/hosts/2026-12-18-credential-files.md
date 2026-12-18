# Host credentials: 0600 files named by `host.json`, migrated once at deploy

## Context

[The host configuration topology](2026-12-18-host-config-topology.md) gives secrets one
authority: 0600 credential files named by `host.json`. On 2026-12-18 the secrets of the four
production hosts sat elsewhere:

- every host had a legacy `~/.meiva/.env` with provider keys, tokens and many retired settings;
- one host had `CLAUDE_CODE_OAUTH_TOKEN` in its host LaunchAgent's `EnvironmentVariables`.

The running host never loads the legacy `.env`. Its harness children carry no variable from it,
and every Native model with `model_credentials_from_runner` logs that its credential was not
delivered. The only delivered secret was the plist token, which reaches Claude Code sessions
through the harness allowlist. The files already in the host home (`host-local.token`,
`cluster-peer.token`, `node-key.hex`, `NativeConfig.key_file`) show the pattern this decision
generalizes: a private file inside the home, read by `_read_private_file` in
`services/agent_runner/agent_host/invocation/host_runtime/config.py`.

## Decision

- **Layout.** `<host home>/credentials/` is mode 0700. It holds one file per credential, named
  after the credential's variable name, with mode 0600 and owned by the host user. The file holds
  the value and a trailing newline.
- **Reference.** `host.json` gains `credentials`, a map from a credential name to the absolute path
  of its file. A name must belong to a closed vocabulary: `CLAUDE_CODE_OAUTH_TOKEN` plus the
  `key_envs` of the model catalog. At start the host reads every listed file and refuses to start
  in any of these cases:
  - a name is unknown;
  - a file is missing, empty, a symlink, outside the home, not owned by the host user, or not
    exactly 0600;
  - the directory is not 0700.
- **One reader.** Only the host reads credential files. It translates each one into the
  vocabulary of the consumer it launches:
  - the OAuth token goes into the environment of a Claude Code CLI;
  - the provider keys become the `ProviderKeys` of its Native graphs.

  No other child receives a credential. That covers exec children, schedules, sidecars, the SDK
  under a harness CLI, and the operator's shell.
- **One migration.** A deploy-time step (`host credentials migrate`, run by the cutover before
  activation) does the move:
  1. It copies the vocabulary names from the legacy `.env` and the host plist into credential
     files.
  2. It points `host.json` at those files.
  3. It moves `~/.meiva/.env` and its `.env.*` siblings into the cutover's backup directory.
  4. The cutover reinstalls the host plist without those names.

  The step either completes or refuses. A refusal needs a manual fix, and a rerun of the step
  is idempotent. Every other key in the legacy file is deleted along with the file.
- **Expand, then contract.** The release that reads `credentials` ships and is deployed before the
  release that writes it. The writing release also removes the old sources: the plist token
  passthrough, the runner-environment projection and the host's managed-credentials `.env` read.

## Alternatives rejected

- **One `credentials.env` file.** It brings back a dotenv parser and a second override plane for
  one consumer. Per-name files reuse the existing private-file reader.
- **Credentials in `host.db`.** The host writes `host.db`, and secrets would then be copied into
  every database backup. A secret is bootstrap input, not runtime state.
- **macOS Keychain or encryption at rest.** These are not portable to Linux hosts. They also add
  unlock and recovery paths for a threat that file mode already bounds on a single-user host.
- **Migrating every secret-looking key.** Most of them have no reader (gateway, Redis,
  PostgreSQL, IM bridges). Keys nobody reads are deleted, not moved.

## Consequences

- A Native agent whose provider key is migrated starts receiving it. This changes Native agents
  that are starved today.
- Operator scripts that relied on the `.env` fallback (`process_provider_keys`,
  `scripts/model_registry/check_model_updates.py`) need keys the operator exports.
- Rotation means editing the file and restarting the host. Nothing watches the file.
