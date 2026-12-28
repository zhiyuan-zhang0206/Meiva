# Thin Rust host supervisor daemon (`meiva-host-root`)

Decision (2026-12-25, pending joint review before merge and cutover): implement the resident
host supervisor daemon in Rust at `meiva_meta_harness/host_root/rust_supervisor/` with exact
5-route wire parity against `base/api_contracts/host/root.py`, keeping Python `host_root`
unchanged until cutover completes and the Python daemon is deleted.

Why: the resident supervisor runs outside individual Python releases. Running it as a Python
FastAPI/uvicorn process couples its availability to a Python virtualenv, forces it to self-exit
after activating another commit, and keeps ~72 MB RSS resident just to serve occasional
loopback/tailnet lifecycle requests. A single stripped Rust binary (~1.36 MB, ~2.80 MB RSS,
~10.06 ms startup) stays release-independent and eliminates Python runtime overhead between
maintenance operations.

## Five questions (`docs/conventions/technology-selection.md`)

1. **Boundary** — `meiva-host-root` owns the `/root/v1/*` authenticated control-plane HTTP
   listener (`status`, `stop`, `start`, `stage`, `activate`), strict bearer authentication via
   `<host_home>/meiva.token`, `host.json` bootstrap validation, atomic `current`/`previous`
   (and optional `harness/current`) symlink swaps, `launchd`/`systemd --user` service lifecycle
   orchestration via `ServiceSupervisor`, safe `.tar.gz` archive validation/extraction, bridge
   plist retargeting, and atomic deploy metrics persistence (`last-stop.json`,
   `last-start.json`, `state/deploy-runs/<release_id>.json`). It does **not** re-implement
   Python `.venv` creation, `pnpm` web pooling, or `host_units` rendering; `SubprocessStageBuilder`
   delegates those steps to a one-shot Python subprocess that exits immediately after staging
   to release all Python memory.
2. **Prior art** — Mature resident supervisors pair a small static HTTP daemon with the OS
   service manager (`launchd` `gui/<uid>/<label>` on macOS, `systemctl --user` on Linux).
   This follows rung 3 for solved pieces (`serde`, `serde_json`, `tiny_http`, `sha2`, `subtle`,
   `flate2`, `tar`, `plist`) and rung 1 (POSIX `flock`, `statvfs`, `O_NOFOLLOW`, `std::net`)
   where platform primitives are sufficient.
3. **Simplest option** — A synchronous multi-worker `tiny_http` server (8 workers) with a single
   atomic operation lock returning HTTP 409 on concurrent mutations and an exclusive POSIX
   `flock` on `state/deploy-runs/activation.lock`, plus a tiny loopback HTTP/1.1 client over
   `std::net::TcpStream` for `/healthz`, `/login`, and `/host-local/quiesce`. This avoids
   `tokio`/`hyper`/`reqwest`/`rustls` dependency and binary-size bloat while serving low-QPS
   control-plane traffic.
4. **Failure prevented** — Eliminates the resident supervisor's dependency on the Python
   release venv it manages (including self-exit after activating a new commit) and avoids
   duplicating `uv`/`pnpm`/`host_units` build logic in a second language. Failure modes we own
   and cover with tests: strict `#[serde(deny_unknown_fields)]` drift versus Pydantic
   `_RootWire`, tar traversal and link-escape validation, `meiva.token` permission/symlink
   checks, constant-time token comparison, subprocess timeout/stderr/JSON-output handling in
   `SubprocessStageBuilder`, and atomic cross-step downtime persistence.
5. **Limit signal and exit** — Revisit if dual Python/Rust implementation survives past one
   release cycle without starting cutover, if `tiny_http` lacks a transport requirement (for
   example TLS or HTTP/2), or if one-shot stage subprocess orchestration proves fragile. Exit
   path is either completing Phase 3 below (deleting the Python daemon) or reverting by deleting
   `meiva_meta_harness/host_root/rust_supervisor/` before cutover.

## Module layout

- `src/wire.rs` — strict serde wire types matching `base/api_contracts/host/root.py`,
  `health.py`, and `peer_exchange.py`.
- `src/server.rs` — `tiny_http` server enforcing bearer auth, 5-route dispatch, 409 mutation
  serialization, and bounded streaming uploads for `POST /root/v1/stage`.
- `src/lifecycle.rs` — shared ports (`Clock`, `HostProber`, `RootRuntime`) and `status`,
  `stop`, `start`, and `stage` workflows.
- `src/activate.rs` — `activate_release` workflow (preflight, quiesce/stop, atomic symlink
  swap, host/beside/bridge reload, and metrics finalization).
- `src/stage_builder.rs` — `StageBuilder` trait, `SubprocessStageBuilder` (one-shot Python
  stage delegation with timeout, bounded stdout/stderr pipes, and strict JSON output check),
  and `FakeStageBuilder` (opt-in `--supervisor fake` only).
- `src/supervisor.rs` — `ServiceSupervisor` (`LaunchdSupervisor`, `SystemdSupervisor`,
  `FakeSupervisor`).
- `src/config.rs`, `src/auth.rs`, `src/fs_ops.rs`, `src/http_client.rs`, `src/metrics.rs`,
  `src/plist.rs`, `src/archive.rs` — focused infrastructure modules.

## Wire contract alignment with `origin/main`

The daemon enforces the **exact 5-route contract** in `base/api_contracts/host/root.py`:

- **Token file**: `<host_home>/meiva.token` (`0600`, regular file, `O_NOFOLLOW`, `O_NONBLOCK`,
  `<= 1024` bytes, trimmed ASCII without internal whitespace), compared via SHA-256 +
  `subtle::ConstantTimeEq`.
- **Routes**: `GET /root/v1/status`, `POST /root/v1/stop`, `POST /root/v1/start`,
  `POST /root/v1/stage`, and `POST /root/v1/activate`. Empty `degraded` lists are omitted to
  match `exclude_if=_nothing`. `GET /root/v1/status` is the authenticated health endpoint.
- **No speculative routes**: `GET /root/v1/health` and `POST /root/v1/rollback` are intentionally
  absent (both return HTTP 404). Schema-free reverts call `POST /root/v1/activate` with an
  explicit old `release_id`; schema-bearing rollbacks go through `rollout.zsh back` so a bare
  `previous` symlink flip cannot collide with database schema migrations.
- **Single-source staging**: in `--supervisor launchd` and `--supervisor systemd` modes,
  `SubprocessStageBuilder` invokes `<current>/.venv/bin/python -I -B -c ...` (or an explicit
  `--stage-command` override) running `meiva_meta_harness.host_root.staging.default_stage_steps()`
  (including `stage_rust_pools` for `<host_home>/shared/rust-builds/<hash>`)
  with a bounded timeout (`--stage-timeout-s`, default 1800s matching
  `DEPLOY_UV_PNPM_TIMEOUT_S`), captures stdout/stderr without pipe deadlock, parses
  `{"staged_bridges": [...]}` from the final stdout line, and releases all Python memory when
  the subprocess exits.

## Measured benchmarks (macOS arm64, 5 runs, isolated temp home)

Measured against an isolated temporary `host_home` (no production home touched), polling
`GET /root/v1/status` until HTTP 200 and reading resident memory via `ps -o rss= -p <pid>`.
Rust runs with `--supervisor fake` (release, stripped, `opt-level = "s"`, `lto = "thin"`);
Python runs `python -m meiva_meta_harness.host_root`.

| Metric | Rust `meiva-host-root` | Python `host_root` | Ratio |
|---|---|---|---|
| Stripped binary size | 1.361 MB (1,427,296 bytes) | Python interpreter + venv | single binary |
| Startup to HTTP 200 (median) | 10.06 ms (5.08–15.92 ms) | 386.83 ms (376.77–430.18 ms) | ~38.5x faster |
| Resident memory RSS (median) | 2.80 MB (2,864 KB) | 71.55 MB (73,264 KB) | ~25.6x lower |

## Cutover and Python `host_root` retirement plan

To avoid carrying two resident supervisors long term, cutover follows four finite phases:

1. **Phase 0 (this PR, hold merge for joint review)** — Self-contained crate under
   `meiva_meta_harness/host_root/rust_supervisor/`, explicit cross-language Pydantic parity
   runner (`meiva_meta_harness/host_root/rust_supervisor/parity_check.py`, including unmodified
   Python `RootControlClient` calls), `SubprocessStageBuilder`, and measured benchmarks. Zero
   changes to production runtime.
2. **Phase 1 (CI & packaging wiring)** — Add a Rust CI job (`cargo fmt --check`,
   `cargo clippy --all-targets -- -D warnings`, `cargo test`, `cargo build --release`, and
   `parity_check.py`) and wire release artifact packaging/distribution of `meiva-host-root`.
   Optionally expose a dedicated Python CLI entrypoint for the one-shot stage builder once
   Python `app.py`/`server.py` are retired.
3. **Phase 2 (single-host canary)** — Switch one host's LaunchAgent plist from
   `python -I -B -m meiva_meta_harness.host_root` to `meiva-host-root` inside an Aqua GUI
   session. Verify `stop`, `start`, `stage` (end-to-end via `SubprocessStageBuilder`, verifying
   RSS returns to ~3 MB after exit), `activate` (confirming the Rust daemon stays alive across
   Python release commit changes), explicit old-`release_id` revert, bridge retargeting,
   SSH-vs-Aqua refusal, and `deploy-runs` / `last-stop.json` / `last-start.json` parity.
4. **Phase 3 (fleet cutover and deletion)** — Roll `meiva-host-root` to all hosts, then delete
   the Python HTTP daemon modules (`app.py`, `server.py`, `lifecycle.py`, `deploy_metrics.py`,
   `__main__.py`) in a single cleanup PR while keeping `staging.py` (invoked one-shot by
   `SubprocessStageBuilder`) and thin client/orchestrator modules (`client.py`,
   `orchestrate.py`, `archive.py`, `targets.py`).

## Phase 3 completion

Fleet cutover completed on all four hosts before source retirement. The Python HTTP server,
activation implementation, root-install fallback and package-rename guard can therefore be
removed together. The Rust listener owns the resident control plane, and release staging and
pruning still use one-shot Python helpers. The wire check exercises the compiled binary against
the canonical Pydantic models and the production Python HTTP client.

On a fresh host, the first root unit points at an explicit Rust binary and gives it the
installing CLI's Python executable for the first stage. Staging prefers `current/.venv/bin/python`
as soon as it exists. Reinstalling after initial activation lets the unit follow the selected
release's Rust binary.
