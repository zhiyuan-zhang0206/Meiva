# Rust static binaries for `meiva-mcp-bridge` and `meiva-fast` CLI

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
Python implementations:

- `meiva_meta_harness/desktop/rust_bridge/` -> `meiva-mcp-bridge`
  - Dependencies: `libc`, `serde_json`, `sha2` (no async runtime, no HTTP client).
  - Exact wire parity with `mcp_socket_bridge.py` (including PR #237 camelCase normalization,
    `MEIVA_CHROME_MCP_SOCKET` / `MEIVA_COMPUTER_MCP_SOCKET` / `MEIVA_AGENT_ID` /
    `MEIVA_HOST_SDK_SOCKET` / `MEIVA_HOME`, bounded 64 MiB line reads, 60 s monotonic deadline,
    no-retry-after-write semantics, browser-only upstream rejection retry, and clean EOF /
    `SIGTERM` shutdown).
  - Paired with `meiva_meta_harness/desktop/rust_bridge_bin.py`, an opt-in resolver gated by
    `MEIVA_RUST_MCP_BRIDGE` or an installed sibling binary at
    `meiva_meta_harness/desktop/rust_bridge/meiva-mcp-bridge`.
- `meiva_meta_harness/cli/rust_client/` -> `meiva-fast`
  - Dependencies: `libc`, `serde_json` (synchronous loopback `TcpStream` HTTP/1.1 with
    `Content-Length` and chunked-transfer decoding; no TLS, no DNS, no proxy env, no redirects).
  - Covers `agents ls`, `agents status`, `agents timeline`, `agents send`, `machines`, and
    `status` against local `host.json` + `meiva.token` (mode `0600`, `O_NOFOLLOW`).

## Note on env var name

The real repository env var in `base/host/env/agent_env.py` is `MEIVA_CHROME_MCP_SOCKET`
(`CHROME_MCP_SOCKET_ENV`), not `MEIVA_BROWSER_MCP_SOCKET`. `meiva-mcp-bridge` follows the
canonical `MEIVA_CHROME_MCP_SOCKET` constant and does not accept an invented alias.

## Five questions (`docs/conventions/technology-selection.md`)

1. **Boundary** — `meiva-mcp-bridge` owns only newline-delimited JSON-RPC 2.0 framing, MCP
   camelCase key normalization, agent-id stamping, and Unix-socket forwarding to the existing
   browser/computer daemons; it owns no Chrome session, macOS permission helper, or state file.
   `meiva-fast` owns only argument parsing, strict local `host.json`/`meiva.token` reading,
   loopback HTTP/1.1 calls, and TSV/JSON formatting for high-frequency local commands; it owns
   no database access, remote TLS probing, or host lifecycle mutations.
2. **Prior art** — Standard systems pattern for low-RSS stdio shims and thin control CLIs:
   compiled static native binary using synchronous blocking I/O (Rung 3: mature boring crates
   `serde_json`, `sha2`, `libc`, already present in `ui/app/src-tauri/Cargo.lock`).
3. **Simplest option** — Single-threaded blocking Rust binaries without `tokio`, `reqwest`, or
   `clap` keep the dependency graph to 2-3 crates, keep release binaries stripped with
   `opt-level = "s"` + LTO, and eliminate async runtime overhead while preserving the exact
   serialized request invariant of Python's `SocketLink._lock`.
4. **Failure prevented** — Eliminates per-agent Python interpreter memory overhead and
   tens-of-milliseconds CLI startup tax on hot paths, while preserving strict
   no-retry-after-write delivery guarantees (avoiding double-execution of browser/computer tool
   calls) and strict `0600`/`O_NOFOLLOW` token handling. Failure modes we now own: maintaining
   wire/flag parity with the Python reference implementations during the opt-in evaluation
   period, cross-target binary packaging (macOS arm64/x86_64, Linux) if promoted to default, and
   ensuring `packaging/package_files.py` continues excluding `.rs`/`.lock` from Python wheels
   (note: `.toml` is currently in `_RUNTIME_SUFFIXES`, so `Cargo.toml` files would be included
   as tiny text files unless packaging explicitly excludes Rust crate manifests).
5. **Limit signal and exit** — Two signals govern whether to promote or delete these crates:
   - *Promote (delete Python wrappers / redirect CLI hot verbs)*: release packaging ships
     `meiva-mcp-bridge` and `meiva-fast` on every supported target with parity tests in CI, so
     only one implementation remains.
   - *Exit (delete Rust crates)*: if measured RSS/startup savings do not justify dual-language
     build/packaging cost, or if wire drift recurs across more than two protocol changes before
     cutover, delete both crate directories and `rust_bridge_bin.py`.

## Alternatives rejected

- **Async Rust (`tokio` + `hyper`/`reqwest`)**: adds dozens of crates, larger binaries, and
  multi-threaded runtime memory for strictly serialized 1:1 stdio/loopback-HTTP paths.
- **Replacing Python immediately without packaging**: breaks CI runners and developer machines
  that do not compile Rust or download prebuilt platform binaries. The opt-in resolver keeps
  zero-regression fallback while enabling joint review of cutover and packaging.
- **Adding `MEIVA_BROWSER_MCP_SOCKET` alias**: violates the single-source-of-truth invariant
  in `AGENTS.md` by inventing an env var nothing in Meiva sets.
- **Putting `/target/` in root `.gitignore`**: scoped per-crate `.gitignore` files keep the
  change isolated and avoid touching repository-wide ignore rules.
