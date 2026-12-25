# Thin Rust host supervisor daemon (`meiva-host-root`)

Decision (2026-12-25, pending joint review before merge and cutover): implement the resident
host supervisor daemon in Rust at `meiva_meta_harness/host_root/rust_supervisor/` with wire
parity against `base/api_contracts/host/root.py`, keeping Python `host_root` unchanged until
cutover completes and the Python daemon is deleted.

Why: the resident supervisor runs outside individual Python releases. Running it as a Python
FastAPI/uvicorn process couples its availability to a Python virtualenv, forces it to self-exit
after activating another commit, and keeps ~72 MB RSS resident just to serve occasional
loopback/tailnet lifecycle requests. A single stripped Rust binary (~1.34 MB, ~2.75 MB RSS,
~6.16 ms startup) stays release-independent and eliminates Python startup and runtime overhead.

## Five questions (`docs/conventions/technology-selection.md`)

1. **Boundary** — `meiva-host-root` owns the `/root/v1/*` authenticated control-plane HTTP
   listener, strict bearer authentication via `<host_home>/meiva.token`, `host.json` bootstrap
   validation, atomic `current`/`previous` (and optional `harness/current`) symlink swaps,
   `launchd`/`systemd --user` service lifecycle orchestration via `ServiceSupervisor`, safe
   `.tar.gz` staging archive validation/extraction, bridge plist retargeting, and atomic
   deploy metrics persistence (`last-stop.json`, `last-start.json`,
   `state/deploy-runs/<release_id>.json`). It does not own Python virtualenv construction or
   Next.js builds (`uv`/`node`/`pnpm` remain behind the `StageBuilder` trait boundary).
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
   release venv it manages (including the need to exit and respawn itself after activating a
   new commit) and reduces cold-start and resident memory footprint. Failure modes we now own
   and cover with tests: strict `#[serde(deny_unknown_fields)]` drift versus Pydantic
   `_RootWire`, tar traversal and link-escape validation, `meiva.token` permission/symlink
   checks, constant-time token comparison, and atomic cross-step downtime persistence.
5. **Limit signal and exit** — Revisit if dual Python/Rust implementation survives past one
   release cycle without starting cutover, if `tiny_http` lacks a transport requirement (for
   example TLS or HTTP/2), or if maintaining a second implementation of `host_deploy` unit
   rendering costs more than calling a single shared generator. Exit path is either completing
   Phase 3 below (deleting the Python daemon) or reverting by deleting
   `meiva_meta_harness/host_root/rust_supervisor/` before cutover.

## Wire contract alignment with `origin/main`

During inspection of `base/api_contracts/host/root.py` on `origin/main`, the daemon implements
all five canonical routes plus two proposed additions kept explicit for review:

- **Token file**: uses `<host_home>/meiva.token` (`0600`, regular file, `O_NOFOLLOW`,
  `O_NONBLOCK`, `<= 1024` bytes, trimmed ASCII without internal whitespace) to match
  `meiva_meta_harness/host_root/config.py`, rather than introducing a second token filename.
- **Canonical routes (100% Pydantic parity verified)**: `GET /root/v1/status`,
  `POST /root/v1/stop`, `POST /root/v1/start`, `POST /root/v1/stage`, and
  `POST /root/v1/activate`. Empty `degraded` lists are omitted from serialized JSON to match
  `exclude_if=_nothing`. `POST /root/v1/stage` streams archives up to 512 MiB to disk, validates
  headers, disk headroom, tar safety, and `.meiva-release.json` commit SHA, and records
  `stage_timings`.
- **Proposed additions for review at cutover**: `GET /root/v1/health` (authenticated liveness
  reply returning `ok`, `node`, `root_pid`, `root_sha`) and `POST /root/v1/rollback` (empty or
  `RootRollbackRequest` body, atomically activates the `previous` release symlink and returns
  `RootActivateReply`; fails closed with HTTP 400 when no `previous` link exists). Neither
  route is added to `base/api_contracts/host/root.py` yet in this PR.
- **Honest staging boundary**: in `--supervisor launchd` and `--supervisor systemd` modes,
  `UnconfiguredStageBuilder` fails closed after archive and SHA validation instead of faking
  success, because production Python `.venv` and Next.js build pooling still live in
  `meiva_meta_harness/host_deploy/`. Full end-to-end staging via `--supervisor fake` is
  strictly opt-in for isolated integration and wire-parity tests.

## Measured benchmarks (macOS arm64, 5 runs, isolated temp home)

Measured against an isolated temporary `host_home` (no production home touched), polling
`GET /root/v1/status` until HTTP 200 and reading resident memory via `ps -o rss= -p <pid>`.
Rust runs with `--supervisor fake` (release, stripped, `opt-level = "s"`, `lto = "thin"`);
Python runs `python -m meiva_meta_harness.host_root`.

| Metric | Rust `meiva-host-root` | Python `host_root` | Ratio |
|---|---|---|---|
| Stripped binary size | 1.342 MB (1,407,504 bytes) | Python interpreter + venv | single binary |
| Startup to HTTP 200 (median) | 6.16 ms (4.83–16.46 ms) | 386.83 ms (376.77–430.18 ms) | ~62.8x faster |
| Resident memory RSS (median) | 2.75 MB (2,816 KB) | 71.55 MB (73,264 KB) | ~26.0x lower |

## Cutover and Python `host_root` retirement plan

To avoid carrying two resident supervisors long term, cutover follows four finite phases:

1. **Phase 0 (this PR, hold merge for joint review)** — Self-contained crate under
   `meiva_meta_harness/host_root/rust_supervisor/`, cross-language Pydantic parity runner
   (`meiva_meta_harness/host_root/rust_supervisor/parity_check.py`, including unmodified Python
   `RootControlClient` calls), and measured benchmarks. Zero changes to production runtime.
2. **Phase 1 (contract & build wiring)** — Confirm whether `GET /root/v1/health` and
   `POST /root/v1/rollback` should be added to `base/api_contracts/host/root.py`; add a Rust
   CI job (`cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, `cargo test`,
   `cargo build --release`) and wire release artifact packaging/distribution of
   `meiva-host-root`. Replace `UnconfiguredStageBuilder` with a single toolchain builder that
   invokes `uv`/`node`/`pnpm` and `host_units` rendering directly (removing the need for
   `host_root` Python code during stage and activate).
3. **Phase 2 (single-host canary)** — Switch one host's LaunchAgent plist from
   `python -I -B -m meiva_meta_harness.host_root` to `meiva-host-root` inside an Aqua GUI
   session. Verify `stop`, `start`, `stage`, `activate` (confirming the Rust daemon stays alive
   across Python release commit changes), `rollback`, bridge retargeting, SSH-vs-Aqua refusal,
   and `deploy-runs` / `last-stop.json` / `last-start.json` parity.
4. **Phase 3 (fleet cutover and deletion)** — Roll `meiva-host-root` to all hosts, then delete
   the Python daemon modules (`app.py`, `server.py`, `lifecycle.py`, `staging.py`,
   `deploy_metrics.py`, `__main__.py`) in a single cleanup PR while keeping or later porting
   the thin client/orchestrator modules (`client.py`, `orchestrate.py`, `archive.py`,
   `targets.py`).
