# Rust static binaries for `meiva-mcp-bridge` and single-entrypoint `meiva` CLI

## Context

Two hot-path components pay Python interpreter startup and resident memory costs on every
agent session or operator invocation:

1. **Per-agent desktop MCP stdio bridges** (`meiva_meta_harness/desktop/browser/mcp_wrapper.py`,
   `meiva_meta_harness/desktop/computer/mcp_wrapper.py`, and
   `meiva_meta_harness/desktop/mcp_socket_bridge.py`). Even after removing `mcp`/`pydantic`
   imports (leaving pure stdlib), every agent session spawns resident Python wrapper processes
   for `chrome` and `computer-use` stdio MCP links.
2. **High-frequency local CLI calls** (`meiva agents ls`, `agents timeline`, `agents send`,
   status checks). Every invocation boots Python, imports Pydantic/httpx/argparse, reads
   `host.json` + `meiva.token`, and performs one loopback HTTP call.

This change introduces two self-contained, minimal-dependency Rust crates (`edition = "2021"`,
`rust-version = "1.82"`, matching `ui/app/src-tauri/Cargo.toml`) without altering the existing
Python runtime paths yet:

- `meiva_meta_harness/desktop/rust_bridge/` -> `meiva-mcp-bridge`
  - Dependencies: `libc`, `serde_json`, `sha2` (no async runtime, no HTTP client).
  - Exact wire parity with `mcp_socket_bridge.py` (including PR #237 camelCase normalization,
    `MEIVA_CHROME_MCP_SOCKET` / `MEIVA_COMPUTER_MCP_SOCKET` / `MEIVA_AGENT_ID` /
    `MEIVA_HOST_SDK_SOCKET` / `MEIVA_HOME`, bounded 64 MiB line reads, 60 s monotonic deadline,
    no-retry-after-write semantics, browser-only upstream rejection retry, and clean EOF /
    `SIGTERM` shutdown).
  - Paired with `meiva_meta_harness/desktop/rust_bridge_bin.py`, which checks release-staged
    `<release_dir>/rust-bin/meiva-mcp-bridge` (matching
    `meiva_meta_harness/host_deploy/shared_pools.py:RUST_BIN_DIR`) first, then an installed
    sibling binary at `meiva_meta_harness/desktop/rust_bridge/meiva-mcp-bridge`, with
    `MEIVA_RUST_MCP_BRIDGE` override and transparent fallback to the Python wrappers when absent.
- `meiva_meta_harness/cli/rust_client/` -> `meiva` (package `meiva-cli`, binary `meiva`)
  - Dependencies: `libc`, `serde_json` (synchronous loopback `TcpStream` HTTP/1.1 with
    `Content-Length` and chunked-transfer decoding; no TLS, no DNS, no proxy env, no redirects).
  - **Single-entrypoint design (`bin/meiva`, zero dual-command concept)**: there is no separate
    `meiva-fast` command for operators or agents to learn.
    - Supported local hot paths (`agents ls`, `agents status`, `agents timeline`, `agents send`,
      `machines`, `status`, when all flags are recognized) run natively in milliseconds over
      loopback HTTP/1.1 with strict `host.json` + `meiva.token` (mode `0600`, `O_NOFOLLOW`) checks.
    - Empty invocations, `-h`/`--help`, unimplemented commands/subcommands, and any unrecognized
      flag replace the current process via POSIX `exec` (`CommandExt::exec`) with the same
      release's Python CLI (`MEIVA_PYTHON_CLI`, or sibling
      `<release>/.venv/bin/python -P -m meiva_meta_harness.cli` located by walking `argv[0]` and
      `current_exe()` hop-by-hop across symlinks so `<release>/bin/meiva -> ../rust-bin/meiva ->
      ../../shared/rust-builds/<hash>/bin/meiva` resolves `<release>/.venv/bin/python` rather than
      the shared pool directory), preserving `argv[1..]`, stdin/stdout/stderr, exit codes, and
      signals with zero parent-process overhead.
  - `meiva_meta_harness/host_deploy/meiva_entry.py:write_release_entry` links
    `<release>/bin/meiva` to `../rust-bin/meiva` when staged (after `install_rust_output` in
    `meiva_meta_harness/host_root/staging.py`), falling back to `../.venv/bin/meiva` otherwise.

## Note on env var name

The real repository env var in `base/host/env/agent_env.py` is `MEIVA_CHROME_MCP_SOCKET`
(`CHROME_MCP_SOCKET_ENV`), not `MEIVA_BROWSER_MCP_SOCKET`. `meiva-mcp-bridge` follows the
canonical `MEIVA_CHROME_MCP_SOCKET` constant and does not accept an invented alias.

## Five questions (`docs/conventions/technology-selection.md`)

1. **Boundary** — `meiva-mcp-bridge` owns only newline-delimited JSON-RPC 2.0 framing, MCP
   camelCase key normalization, agent-id stamping, and Unix-socket forwarding to the existing
   browser/computer daemons; it owns no Chrome session, macOS permission helper, or state file.
   `meiva` (Rust `bin/meiva`) owns only fast-path routing, argument parsing, strict local
   `host.json`/`meiva.token` reading, loopback HTTP/1.1 calls, TSV/JSON formatting for hot
   local commands, and transparent `exec` passthrough to Python for everything else; it owns
   no database access, remote TLS probing, or host lifecycle mutations.
2. **Prior art** — Standard systems pattern for low-RSS stdio shims and thin front-end CLIs:
   compiled native binary using synchronous blocking I/O and POSIX `exec` fallback for cold
   subcommands (Rung 3: mature boring crates `serde_json`, `sha2`, `libc`, already present in
   `ui/app/src-tauri/Cargo.lock`).
3. **Simplest option** — Single-threaded blocking Rust binaries without `tokio`, `reqwest`, or
   `clap` keep the dependency graph to 2-3 crates, keep release binaries stripped with
   `opt-level = "s"` + LTO, and eliminate async runtime overhead while preserving the exact
   serialized request invariant of Python's `SocketLink._lock`.
4. **Failure prevented** — Eliminates per-agent Python interpreter memory overhead and
   hundreds-of-milliseconds CLI startup tax on hot paths, while keeping one command name
   (`meiva`), strict no-retry-after-write delivery guarantees (avoiding double-execution of
   browser/computer tool calls), and strict `0600`/`O_NOFOLLOW` token handling. Failure modes
   we now own: maintaining wire/flag parity with the Python reference implementations until
   cutover, and cross-target binary packaging (macOS arm64/x86_64, Linux) if binaries are
   distributed prebuilt (PR #248 already handles `Cargo.toml` wheel exclusion and host-side
   shared `rust-builds` compilation).
5. **Limit signal and exit** —
   - *Cutover (no permanent dual implementations)*: PR #248 landed the Rust CI lane
     (`CI/rust (fmt + clippy + test + build + parity)`), shared `rust-builds` pool
     (`<release_dir>/rust-bin/<binary_name>`), and `Cargo.toml` wheel exclusion. Once both crates
     ship in release archives, **delete** `meiva_meta_harness/desktop/browser/mcp_wrapper.py`,
     `meiva_meta_harness/desktop/computer/mcp_wrapper.py`,
     `meiva_meta_harness/desktop/rust_bridge_bin.py`, and the stdio server loop in
     `meiva_meta_harness/desktop/mcp_socket_bridge.py` so only the Rust MCP bridge remains.
     For the CLI, `bin/meiva` stays the single entrypoint while cold admin commands remain in
     Python behind zero-overhead `exec` until worth porting (zero duplicated command surface).
   - *Exit (delete Rust crates)*: if packaging/maintenance cost outweighs the measured RSS and
     startup gains, or wire drift recurs across more than two protocol changes before cutover,
     delete both crate directories and `rust_bridge_bin.py`.

## Alternatives rejected

- **Exposing a separate `meiva-fast` command**: splits the CLI contract into two binary names
  users and agents have to remember and choose between. Routing inside `bin/meiva` with
  transparent `exec` passthrough preserves one command surface.
- **Async Rust (`tokio` + `hyper`/`reqwest`)**: adds dozens of crates, larger binaries, and
  multi-threaded runtime memory for strictly serialized 1:1 stdio/loopback-HTTP paths.
- **Replacing Python immediately without packaging**: breaks CI runners and developer machines
  that do not compile Rust or download prebuilt platform binaries. Packaging and CI changes
  land together in the dedicated Rust foundation PR.
- **Adding `MEIVA_BROWSER_MCP_SOCKET` alias**: violates the single-source-of-truth invariant
  in `AGENTS.md` by inventing an env var nothing in Meiva sets.
- **Putting `/target/` in root `.gitignore`**: scoped per-crate `.gitignore` files keep the
  change isolated and avoid touching repository-wide ignore rules.

## 2026-12-28 update

The desktop stdio cutover is complete in source. See the
[cutover record](../../history/2026-12-28/desktop-mcp-bridge-cutover.md) for the
required executable, the surviving direct connections, and the wire checks.
