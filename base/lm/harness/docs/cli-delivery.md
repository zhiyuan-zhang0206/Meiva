# Harness CLI and environment delivery

Part of [Provider harness](harness.md).

A harness session starts from the daemon child environment, which is a positive
allowlist and therefore carries no `PATH`: a bare `codex`/`claude`/`agy` would
resolve against the OS default (`/usr/bin:/bin:/usr/sbin:/sbin`), so a spawn
fails even when `which codex` in a shell succeeds. Two rules close that gap.

The environment a session starts from is a required value: the host builds the shared closed
`EXTERNAL_CLI` recipe from `base/host/env/processes.py` and hands the per-session closed view
(`closed_cli_environment`) to the adapter, which never falls
back to the process environment. It carries the recipe's OS keys and launch facts (including the
XDG/DBus environment, proxies, user `HOME`, `MEIVA_NODE_HOME`/`MEIVA_HOME`, and the SDK tool
socket/interpreter while SDK tools are enabled) and no credential value. Each external CLI runs on
its own default login and config home: its ambient-auth and config-dir variables (including
`CLAUDE_CONFIG_DIR` and `CODEX_HOME`) are removed by the table, and the adapter spawns the child
with exactly that mapping. Probes use the `EXTERNAL_PROBE` recipe
with the same OS keys, `HOME`, `PATH` and auth closure as the session.

`base/host/env/harness_binaries.py::harness_child_path` rebuilds `PATH`: the host's own entries first,
then the directories harness CLIs install into (`~/.local/bin`, `~/.npm-global/bin`,
`~/.bun/bin`, `~/.claude/local`, `/usr/local/bin`, `/opt/homebrew/bin`), then the
system dirs. `meiva_python_env` sets `MEIVA_PYTHON` to the absolute path
of `meiva_python.sh` and pins the host's `sys.executable` in
`MEIVA_PYTHON_EXECUTABLE`. The Claude session allowlist preserves both
values. Managed SDK shell sessions pin their own interpreter the same way,
including sessions created by `meiva.shell.run_background`.

The launcher runs the pinned interpreter with `-P` for `-c`, `-m`, and script
invocations. Python skips its implicit working-directory or script-directory
import entry, so running the SDK from a different checkout uses the package
installed in the pinned interpreter's environment. The launcher leaves
`PYTHONSAFEPATH` unset in a clean environment, so a child Python process uses
its usual import behavior. Scripts that need sibling modules must make those
imports available explicitly.

The binary directory list in `base/host/env/harness_paths.py` feeds both
adapter probing and the PATH built for Host-managed launchd jobs.
`harness_unit_path` appends and validates those directories before the unit
is written. The standalone External Bridge uses its own Python and discovers
the running Antigravity process directly.

Each adapter then spawns the path it resolved, not the name: `codex` and `agy` cache
the resolution, and the Claude Code session passes the SDK a `cli_path` because the
SDK resolves a bare name with `shutil.which` against its own process environment. A
failure names the PATH and every directory that was searched instead of a bare
`No such file or directory`. A successful search returns an absolute path before
the child changes to its workspace, including when PATH contains relative entries.
The path keeps symlinks intact; it does not resolve their targets. An explicitly
configured path containing a separator is validated and returned unchanged.

Hosted Claude Code and Codex sessions start with their native exporters disabled.
