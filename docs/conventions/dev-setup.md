# Dev setup

Generic dev procedures that sit on top of [`runbook.md`](runbook.md): the
first-time host enrollment flow and development in a worktree. The
runbook stays deployment-agnostic; this doc covers the per-developer setup steps.

A specific deployment's concrete machine roster, SSH access pattern, cloud-host
access, host layout, and which local files hold which credentials are
user-specific and not generic — they belong in your own private deployment
notes, not here. The placeholders to fill in: a browser on another device
reaches a host at its configured HTTPS name, which leads to the web server, and
other hosts reach it at its peer listener (`peer` in `host.json`); secrets live in the host credentials file named by
`host.json` (`credentials_file`, mode `0600`) plus per-machine `~/.meiva/secrets/*.env`, and SSH
keys are per dev machine.

## Tool caches

Every tool's cache lives under `.cache/<tool>/` (`.cache/pytest`,
`.cache/ruff`, ...), ignored by the single root
`/.cache/` line in `.gitignore`. Configure a newly added tool the same way
instead of letting it drop a cache dir at the repo root.

## Joining a runner

Acquire the checkout's dependencies using the
[deployment procedure](../../meiva_builtins/skills/platform/meiva-guide/deploy/SKILL.md). A host runs the agent host, deployed through `meiva-root`: `meiva update`
updates this host, `meiva update --all` the fleet; see the [runbook](runbook.md).

## Development in a worktree

`.python-version` selects the CPython minor series used by the project (`3.12`),
accepting any `3.12.x` patch release. The local authority store requires SQLite
3.51.3 or newer for WAL writes. `scripts/provision/project_python.py` applies both
rules for worktrees and CI: it takes an interpreter already on the machine that
fits, else has uv install one, else stops and asks for a newer uv. Check an
explicit interpreter with `python3 scripts/provision/project_python.py --check <python>`
before using it for migration or daemon setup. The write factory
enforces the floor, and the authority tests exercise it with real databases.

A worktree is a checkout, not a deployment: it owns no cluster. Use its own real
`.venv`, never a symlink to another checkout's environment. Development invokes
`.venv/bin/meiva` directly; the host's bare `meiva` runs the cluster `$MEIVA_HOME` names.
Package acquisition and Git hooks are separate from starting a cluster.

A symlinked `.venv` does not fail loudly. Pyright follows the environment's
editable install back to the checkout that owns it, so a symbol the branch adds
locally reads as `"<Name>" is unknown import symbol` and its arguments as
partially unknown — a pre-push rejection naming the branch's own new code while
`grep` finds the symbol and `.venv/bin/python -c 'import …'` imports it. The
environment is the stale one, not the code; `uv sync --frozen` builds the
worktree its own in seconds.

`scripts/setup-worktree.sh <task>` is the one command that makes a worktree. It
fetches `origin/main`, adds `.worktrees/<task>` on branch `dev/meiva-<task>`
(`--branch` and `--base` override; a branch you push must still start with `dev/`), creates the worktree's own real `.venv` and installs the
locked Python graph in one uncompiled pass (`meiva_meta_harness/cli/python_install.py --locked --inexact --no-compile-bytecode --no-offline-export`),
runs `pnpm install --frozen-lockfile` (cloning hoisted `ui/web/node_modules` from the
host's content-addressed pnpm store), and verifies the shared git hooks and the
editable-install guard (an inherited `VIRTUAL_ENV` is cleared) — without creating a
cluster.
Re-running it only re-bootstraps; after a failure, run it again with no argument
inside the worktree. A worktree made by another tool (Claude Code's
`.claude/worktrees/<name>/`) is completed the same way; the main clone is refused.

```bash
bash scripts/setup-worktree.sh <task>   # last line: worktree ready: <path> (branch <branch>)
cd <printed-worktree-path>             # a script cannot change your directory
.venv/bin/pytest <selected test files>
```

For a manual dependency operation in an existing worktree, clear inherited
`VIRTUAL_ENV` and run `scripts/host_ops/guard_editable_venv.py` first.

### Refreshing a venv after a lock change

A lock change does not reach an existing venv. Pulling moves `uv.lock` and
`pyproject.toml`; nothing reinstalls. A checkout whose venv predates the lock then
fails in ways that read as source bugs — an `ImportError` for a symbol the newer
dependency provides, or collection errors in the suites that import the module — while
CI, which installs from the lock, stays green. Refresh every checkout you run tests in
after a pull that moves the lock or the pins, and check it without changing anything:

```bash
uv sync --frozen              # install both runtime workspace packages and dev tools
uv sync --frozen --dry-run    # "Would make no changes" = in sync; a "Would install" line = stale
```

The development workspace is virtual. It installs editable MMHR, MH, and SDK
packages into this checkout's venv. Deployment selects one runtime package
from the same lock with `--package meiva-meta-harness` or `--package meiva-harness`,
`--no-default-groups`, and `--no-editable`. Build production wheels from a Git
worktree with `uv build --wheel --package <name>`. A release venv is built at the
permanent destination used by its generated console script.


`python meiva_meta_harness/cli/python_install.py --locked --inexact` installs the same pins through the
machine's configured index, and `scripts/setup-worktree.sh` runs it for a worktree. The
main clone is not covered by that script: only running one of these commands in it
refreshes its venv.

Smoke before trusting local results: `uv sync --frozen --dry-run` prints "Would make no
changes", and `.venv/bin/pytest --collect-only -q <affected suite>` collects without
errors.

**Which home a worktree reads.** With `MEIVA_HOME` unset the home is `~/.meiva`; on a
development machine that also runs production, that is the production cluster. A
home that carries its own `<home>/source` checkout is operated only by that
checkout's CLI: a worktree's CLI refuses every command against it, `status`
included (bare `meiva` and a lone `-h`/`--help` excepted), and names the CLI to run;
read production with the host's bare `meiva`.

**The convention: a development tool that imports application code runs in a home of
its own.** Any script, test run or subagent that imports application code, run in a
development checkout, sets a temporary `MEIVA_HOME` first, once, at the top of the process
tree (or runs inside the Docker verification boundary). Left unset, the home is
`~/.meiva`, and on a host that runs production that is production:

```bash
export MEIVA_HOME="$(mktemp -d)"   # a throwaway home: no .env
```

Code enforces this in one place only, where the convention is sure to be broken by
nobody's choice: the git hooks. pre-commit and pre-push launch scripts on every commit,
so each hook script that reaches application code calls `boot_actions.enter_scratch_home()`
itself (only when run as a program; `scripts/tests/test_hooks_scratch_home.py` derives the
hook scripts from `.pre-commit-config.yaml`). The test harness sets a temporary home
before any import. Every other script is run by a person or an agent on purpose, and the
convention is its only guard.

Do not rebase or rewrite a checkout while a cluster runs from it: its root manifest
and loaded source must remain coherent. Source checkout editing is development work;
it is not a production update mechanism.

**Choose the check that proves the change:**

- Targeted tests need no running cluster. The test harness uses temporary SQLite
  homes and isolated configuration. Never use a real cluster home for
  test imports or a production endpoint as a test fixture.
- A DB/SDK script needs a home that has been explicitly named with
  `MEIVA_HOME`; a throwaway home starts with empty SQLite state. Imports, lint
  scripts and codegen hooks work there as they do in CI.
- End-to-end agent/frontend behavior runs in CI (a real agent-host
  subprocess and browser against throwaway SQLite homes).
- A preview someone looks at (a frontend build, an API route) is a whole host
  of its own: a fresh `MEIVA_HOME` with that home's own SQLite state, agent host and
  frontend (the legacy cluster lifecycle CLI that brought one up was retired). One frontend talks to one backend. Never proxy a
  preview's `/api` to a production host, or start a preview with a production home
  or its state databases.

See [AGENTS.md](../../AGENTS.md) for the worktree and PR workflow.

## Environment isolation for agent tasks

The host `.venv` installs only first-party runtime, development, and built-in skill
dependencies. It no longer pre-installs generic agent execution libraries such as
`pandas`, `scipy`, `matplotlib`, or `scikit-learn`. Agent tasks that require extra
third-party libraries must run in isolated task environments (for example via
`uv run --with <package>` or a dedicated business repository environment) rather than
polluting the host `.venv`.

## Machine Python indexes

Dependency acquisition and updates share `meiva_meta_harness.cli.python_install`: users invoke
its standalone script; the updater retains its imported functions before switching
source and passes the target repo explicitly. Historical canonical targets need
not contain the new helper. All updater uv steps share one process-tree deadline.
The committed `uv.lock` stays on canonical PyPI origins. A host mirror changes
artifact transport only: offline `uv export --locked` validates freshness and
exports exact requirements, hashes and markers; `uv pip install --no-deps
--require-hashes` installs them into the real checkout venv; a separate isolated
editable build points Meiva at that same checkout. Exported requirements are
short-lived scratch files, never a second maintained lock. A stale or
noncanonical lock fails before the venv changes; mirror hash failures stop before
the editable build. A failed install is not a transactional rollback of every
package. The updater retains its existing editable-record recovery and bound.

Index precedence is explicit `UV_DEFAULT_INDEX` / `UV_INDEX_URL`, then uv
configuration, then `PIP_INDEX_URL`, then pip configuration, then PyPI. A
profile exported into the shell (`scripts/mirrors/cn.env`) is real environment;
the helper also reads the unit's existing `mirror.env` without replacing real
environment values. Native command boot preserves this precedence
across both uv single-index aliases while loading `.env` and `mirror.env`, before
an update enters the helper. Additional index settings are not merged into them.
The pip bridge reads only index settings, with global, user, target-venv and
`PIP_CONFIG_FILE` precedence; `[install]` overrides `[global]`, an existing
explicit config file suppresses user files, and `PIP_CONFIG_FILE=/dev/null`
disables file discovery. uv itself does not read pip configuration. No tool
configuration is rewritten, and index credentials stay out of command arguments.
Multiple/additional/explicit-only indexes are rejected explicitly; this is not a
replacement for uv's multi-index/source resolver.

Updates exclude the dev group and preserve already-installed extras. Installer
runs include the project's default groups. Official PyPI uses native
`uv sync --locked --inexact`; both paths preserve the lock's versions and hashes.
The entry point ignores machine resolver configuration when validating the lock,
while uv still reads project metadata, default groups and dependency markers.
Only index selection is bridged from machine configuration files; non-index
uv.toml settings (including TLS/transport settings) are not translated. Existing
transport/cache/TLS environment variables remain inherited. A configured
`UV_CONFIG_FILE` is read for index discovery, then removed from child environments:
explicit machine resolver settings must not enter lock validation. Hosts requiring
custom certificates must provide supported uv environment settings; the helper
does not silently claim compatibility with every machine uv.toml option.
Build isolation remains enabled by default. Runtime lock hashes do not introduce
new build-backend pins; build dependencies retain uv's existing build semantics.

A running old updater cannot acquire this helper through a changed source tree.
In particular, its pre-update staging sync may still use the old mirror-incompatible
command. First rollout must verify which updater code executes prepare; a merged
change alone is not proof that an already-running updater can install itself.
