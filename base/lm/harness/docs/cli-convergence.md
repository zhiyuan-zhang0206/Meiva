# External harness CLI convergence and delivery

Part of [Provider harness](harness.md).

## Where the CLI comes from

The session environment, `PATH` rebuild and resolved-path spawning are owned by
[Harness CLI and environment delivery](cli-delivery.md).

## CLI updates (unpinned, upgrade-only)

External harness CLIs are not pinned to checkout-local versions. Instead, missing
CLIs are installed at latest and installed CLIs are updated with their native
`<binary> update` command monotonically (`new_version >= old_version`) so
automatic maintenance never downgrades a host:

1. **Catalog owner:** `meiva_meta_harness/host/env/harness/catalog.py` defines the
   canonical specifications (`CATALOG`), the default daily auto-update set
   (`AUTO_UPDATE_CLIS = ("claude", "codex", "agy")`), latest-install fallback
   commands (`install_command`), native update arguments (`native_update_args`),
   required Claude CLI flags (`CLAUDE_REQUIRED_FLAGS`), and pure version ordering
   helpers (`is_upgrade_or_equal`, `version_key`).
2. **Local convergence engine:** `meiva_meta_harness/host/env/harness/convergence.py`
   runs one update at a time under a file lock
   (`$MEIVA_HOME/run/harness-cli-update.lock`). It does not look at running sessions; see
   [Updates under a running session](#updates-under-a-running-session). When `claude`, `codex`, or `agy`
   is already installed, it runs `<resolved_bin> update` in an allowlisted
   environment preserving `PATH`, `HOME`, the CLI's own config/home variable
   (`CODEX_HOME` or XDG directories; Claude has none and resolves `HOME/.claude`),
   temp dirs, and proxy variables without leaking unrelated secrets:
   - **Claude (`claude`):** falls back to the vendor install script when absent.
     After updating, it verifies `--version` (`new_version >= old_version`) and
     checks that all flags in `CLAUDE_REQUIRED_FLAGS` are present in
     `claude --help`. On failure, it atomically restores the previous symlink
     target (or same-directory backup) and records `failed` in `install-log.jsonl`.
     After a verified pass, it retains the latest 2 version binaries under
     `~/.local/share/claude/versions/` plus any binary currently held open by a
     running process; if open-file inspection (`lsof`) is unavailable or fails,
     pruning is skipped rather than risking deleting an active binary.
   - **Codex (`codex`):** asks npm for the latest version first. When the installed one is current,
     nothing runs and no file changes: `codex update` installs the npm package again even then, and
     the new files would make the Host reopen every Codex session. Otherwise, and when npm gives no
     answer, it runs native `codex update` (falls back to
     `npm install -g [--prefix ...] @openai/codex@latest` when absent), verifies
     `--version >= old_version`, and rolls back via symlink/same-directory backup
     or reinstalling the immediately preceding version if verification fails.
   - **Antigravity (`agy`):** backs up the existing binary to a sibling temp file
     in the same directory before running native `agy update` (falls back to
     `staged_install_command` into a staging directory when absent), verifies
     `--version >= old_version`, atomically restores the backup with `Path.replace`
     on failure/downgrade, and removes the backup on success.
   - Structured, redacted outcomes (`status`, `previous`, `installed`,
     `previous_target`, `flags_ok`, `rolled_back`, `detail`) are appended to
     `$MEIVA_HOME/onboarding/install-log.jsonl`.
3. **Daily schedule:** `harness-cli-update`
   (`schedules/jobs/harness/harness-cli-update-schedule.py`) runs at 04:30
   cluster time on every host where a user enabled it, keeping `claude`, `codex`,
   and `agy` up to date without waking agents or opening user tasks.
4. **Claude login keepalive:** `claude-auth-keepalive` (`schedules/jobs/harness/claude-auth-keepalive-schedule.py`)
   runs one minimal `claude -p` per machine every six hours so the CLI refreshes its own login; it never calls the
   OAuth refresh endpoint or touches credentials (see `schedules/README.md`).

## Updates under a running session

An update can replace the files of a CLI that a session still runs, whether the daily schedule or
the user started it.

- **Claude** installs each version as its own file and moves a symlink. A running process keeps its file.
- **Antigravity** replaces its one binary. A running process keeps working: on 1.6.3 it ran foreground
  and background commands after the replacement and never started the file on disk.
- **Codex** breaks. A running `codex app-server` starts the `codex-code-mode-host` it finds on disk, and an
  old server cannot talk to a new one. Every command tool then fails with `failed to read code-mode
  host hello` (seen from 0.166.0 to 0.180.0).

`HarnessAdapterFacts.survives_cli_replacement` states this per harness. For a harness that does not
survive it, the Host notes two files when it opens a session: the launcher that the configured path
resolves to, and the binary it starts (npm's `codex.js` starts the native binary in its own place, or
as a child on a Node without `process.execve`). The identity of a file is its real path, device, inode, modification time and size. Before
an idle session gets its next input or a compaction, the Host reads both files again. When one
changed or is gone, it closes the session, resumes it on the new CLI and then delivers.

Background work does not hold that session open. Its command tools are already broken, and work such
as a dev server may never end. The work stops with the session, and a System Note tells the Agent
what stopped. Without a new input the session and its background work stay as they are.

Limits:

- The Codex turn that runs during an update is not reopened: its command tools fail until it ends.
  The schedule does not wait for running turns. Turns can be long and overlap, so it could wait
  forever, and it cannot hold back an update by the user.
- A turn that Codex starts by itself, for example when background work ends, gets no check, because
  the Host delivers nothing to start it. The next delivered input does.
- While an installer is between two files, the CLI may not start. The usual start retries cover a few
  seconds; after them the input waits for a newer message, as with any CLI that does not start.
