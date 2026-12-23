# `$MEIVA_HOME` Layout

## What it is

`base/paths/__init__.py` is the single-point resolver for every per-unit path. The root
comes from `base.paths.home.resolve_meiva_home` (env `MEIVA_HOME`, default
`~/.meiva`), read on every call — never captured at import; it is the ambient door of the
pure `home_from_env(env, user_home=...)`, which a function that is handed the environment
calls instead. Only
`meiva_home()` reads the environment; it creates the ambient home (mode 0700), as the keyword
helpers below create an explicit one. The composition root of a process calls it once and
passes the result down.

A helper takes one of two forms. The **pure form** `H(home)` (`skills_dir`,
`logs_path`, `running_sha_path`, `launch_failures_path`, the run
tree — `run_dir`, `exec_run_dir`, `agent_host_lock_path`, the chrome,
computer, permissions-helper and MCP-daemon sockets) derives a path from the home it is handed: it
reads no
environment and creates nothing, so a test hands in `tmp_path` and the process that binds a
socket, takes a lock or writes a file creates the directory.

The helpers that make a directory or sit on the home itself (`logs_dir`,
`permissions_helper_app_dir`, `vault_dir`, `memory_dir`, `workspaces_root`,
`harness_sessions_dir`) take a
required **keyword form** `H(*, home)`: the absolute home is created owner-only (0700, as `meiva_home()` creates the
ambient one) and the helper derives from it, reading no environment; a relative home is refused,
and a call without `home=` is a `TypeError`. `logs_dir` also creates its own directory. No helper derives one
Agent's workspace: it is the path the Host registered, and a process gets it from
its launch spec or the Host SDK.

`base/paths/expand.py` owns what a leading `~` in a path a person typed means: `expand_home(path,
*, user_home)` turns `~` and `~/...` into paths under a home the caller read, keeps an absolute or
relative path as written, and refuses `~user` (another account's home is not something an invocation
reads). It is `strict` and reads no home of its own.

## The three homes

- **User home** — `base/paths/home.py:user_home()` is the one authority for the invoking
  account's home (`~`). Composition roots read it once and hand the value down instead of
  calling `Path.home()`.
- **Meiva home** — `base/paths/home.py:resolve_meiva_home()` resolves `MEIVA_HOME` when set,
  else `<user_home>/.meiva`. It owns the per-unit data tree below.
- **Host home** — `base/paths/host_home.py:host_home(environ, user_home=...)` resolves
  `MEIVA_NODE_HOME` when set and non-empty, else `<user_home>/.meiva/host`. It expands a
  leading `~` against the supplied user home and refuses a relative or `~user` path; it never
  reads `MEIVA_HOME`. The Host owns `host.json`, its local token, state, releases, logs and the
  PTY service socket and ledger. The CLI, runtime and deployed PTY service use this same root.
  The permissions-helper app, label and socket, shared MCP socket and machine MCP config,
  Chrome profile, shared memory vault and default workspace root use the Meiva home.
  The host bootstrap and
  CLI/deploy/bridge/memory consumers use this owner, and the Rust desktop app is parity-tested
  against the shared `meiva_meta_harness/host/tests/fixtures/host_home_cases.json` fixture through
  `ui/app/src-tauri/src/host_home.rs`, shared by desktop auto-login and the external-link
  cluster-Chrome socket lookup. The socket path cases live in
  `base/paths/tests/fixtures/chrome_mcp_socket_cases.json`, consumed by the same Rust
  opener.

The [process table](../../host/env/processes.py) passes the two Meiva homes as
separate launch facts. The [credentials reader](../../../meiva/support/credentials.py) resolves
the file named by `host.json` relative to the host home.

## Layout

A new Agent's workspace is named by its UUID. Older directories keep the number they
were created under: nothing derives a path from either name, the Host registry records it.

```
$MEIVA_HOME/
├── vault/                      # shared memory repository
├── workspaces/<name>/          # agent working directories; each Agent's path is in host.db
├── chrome-profile/             # shared headed Chrome profile
├── mcp.json  mcp_enabled.json  # machine MCP definitions and enable overlay
└── run/                        # Meiva-scoped sockets and pidfiles

$MEIVA_NODE_HOME/
├── host.json                   # host bootstrap and credentials file path
├── meiva.token                 # unified operator, browser, CLI, and peer token file
├── state/host.db               # host registry and state
├── state/agents/<uuid>/agent.db # agent state
└── run/                        # host-scoped sockets and pidfiles
```

## Notes

- `workspaces_path()` owns the `workspaces` path segment (`workspaces_root()` derives
  from it). Do not compose `meiva_home() / "workspaces"` elsewhere.
- The home is `MEIVA_HOME` when set, else `~/.meiva`
  (`base/paths/home.py:resolve_meiva_home`), never from cwd and never from a
  flag: no pointer file, no checkout claim, no in-process override. A home that
  carries its own `<home>/source` checkout is operated only by that checkout's code
  (`base.paths.home.home_checkout_error(repo, home=home)`; `prod_service_checkout_error` applies it to
  service launches). Cluster identity **is** this path — there is no cluster name;
  see [the base overview](../../../meiva_meta_harness/docs/base/base.md).
- **`scratch.py` owns the process's temporary space.** `ScratchSpace` is the port a module takes
  when it needs a directory for one call that no caller holds (a per-install staging tree, a
  per-request unpack, a probe's two files); `TempFileScratch` is the one implementation and
  `SYSTEM_SCRATCH` the instance a process entry hands down. Its `[roots]` declaration covers the
  environment's answer for the temp root and the OS's random name; a caller that already holds a
  directory passes it as `make(parent=...)` and reads neither. A test uses
  `base/paths/tests/fake_scratch.py:FakeScratch`, which mints under a root the test names.
- `run/` exists so ephemeral runtime artifacts (pidfiles, sockets, session
  records) do not litter the home's top level.
- Operational procedures that act on these paths (backup/restore, log reading,
  recovery) are in `.agents/skills/meiva-guide/operations/`.
