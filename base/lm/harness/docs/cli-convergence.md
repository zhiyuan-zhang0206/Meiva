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
   coordinates non-disruptive updates under a file lock
   (`$MEIVA_HOME/run/harness-cli-update.lock`). When `claude`, `codex`, or `agy`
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
   - **Codex (`codex`):** runs native `codex update` when installed (falls back to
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
