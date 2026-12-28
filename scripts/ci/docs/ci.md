# CI Test Infrastructure

Backend shards build fresh per-runner plans and validate whole-file groups before execution:
[Whole-file backend shards](file-shards/file-shards.md).

The weekly dependency report and its single tracked issue are owned by
the scheduled audit workflow: [Weekly dependency audit](dependency-audit.md).

## Scale Benchmark and Structural Budgets

- **Tier-1 PR gates (deterministic, no flaky wall-clock thresholds):**
  - `meiva_meta_harness/agent_host/invocation/host_runtime/tests/test_structural_budgets.py`:
    roster scalability (`N=50` vs `N=1,000`, warm `read_roster` opens 0 `agent.db` / 0 `host.db`
    and cold `host.db` opens once; visible roster payload does not grow with hidden workers),
    saturated transcript `Projector.memory_sizes()` bounds, and cold-start RSS / forbidden-import
    checks for `desktop.browser.mcp_wrapper` and `desktop.computer.mcp_wrapper`.
  - `meiva_meta_harness/external_bridge/tests/test_antigravity_liveness.py`:
    `DescendantTranscriptTracker` settled memory slope (`N=20` vs `N=200`, `< 2 KiB / entry`).
    Kept in `external_bridge/tests/` so `agent_host` never imports `external_bridge`.
- **Tier-2 scale benchmark script (`scripts/ci/scale_benchmark.py`):**
  - Runs in an isolated temporary `MEIVA_HOME` with real SQLite (`host.db` + `N` `agent.db` files),
    real `DeliveryService` + `write_projection`, and a lightweight fake harness session.
  - Usage:
    - Quick smoke (20 agents, 100 mesh msgs + 20 steers): `.venv/bin/python scripts/ci/scale_benchmark.py --quick`
    - Full baseline (100 agents, 600 mesh msgs + 100 steers, roster `N=50, 250, 1000`):
      `.venv/bin/python scripts/ci/scale_benchmark.py --full --json-out report.json --markdown-out report.md`
  - `--write-pool-max-connections N` sets the `agent.db` write pool of the mesh. With fewer
    connections than busy agents (`--full` with 64) it shows what an undersized pool costs.
  - Reports phased RSS, peak RSS, RSS delta per message, FD counts/delta, `SQLITE_BUSY`
    errors (only waits that outlast the 5 s busy timeout, so `0` does not mean no lock waits),
    end-to-end delivery latency (`p50/p95/p99/max`), and `read_roster` cold/warm scaling slopes.
  - Enforces hard correctness invariants: `0` message loss, `0` duplicate deliveries, `0` missed
    `operation_key` deduplications, and `0` `projection_gap` rows (in `agent.db` schema v7+,
    `timeline_items WHERE source = 'projection_gap'` replaced the legacy `host_projection_gaps`
    table).
  - Holds the first fake turn of each steered agent open until a steer lands (at most 20 s), and
    fails when fewer live steers were accepted than agents were steered. Latency therefore
    includes that hold as well as the 0.4 s fake turn.
- **Tier-3 scheduled run:** the report-only `scale-benchmark` job in
  `.github/workflows/scheduled-audits.yml` (daily cron `23 3 * * *` UTC + `workflow_dispatch`)
  runs `scripts/ci/scale_benchmark.py --full`, appends the Markdown table to
  `$GITHUB_STEP_SUMMARY`, and uploads JSON/Markdown artifacts (`retention-days: 14`) without
  blocking PRs.

`pull_requests/` holds `job_rerun.py` — job/workflow tooling; `status.py` owns reusable GitHub CI verdicts; `monitor.py` queries and waits without queue actions; `commands.py` routes the existing CLI; `owner_operations.py` owns GitHub job re-runs. `scripts/ci/cli.py` preserves the CLI and the public `check_ci`, `CIResult`, `CIStatus` imports. Pending or missing workflow execution stays non-green, including aged zero-job queued runs; no status override exists. Cancelled unexpanded matrix-template names are discarded; concrete-named cancellations remain evidence unless replaced by a newer completed result for the same name; normal conclusion and workflow gates then apply. `pull_requests/diagnose.py` — the `scripts/ci/cli.py --diagnose` failure classifier; `shard_counts.py` — the executed-test counts (per shard and directory, and the total against the previous full run) that the backend shards and the `backend test counts (all shards)` job print, plus the root leak guard's findings from the JUnit properties (one annotation and an artifact; a shard that left no JUnit report or ran no test fails there: [CI test gate and executed-test counts](../../../.github/test-gate.md)); `helper_smoke/` (the macOS permissions-helper lane: the signing smoke) — smoke/verification gates.

## Path-Filtered Rust Runtime CI

The `rust` job in `.github/workflows/ci.yml` is gated by `classify_rust` in
`scripts/ci/pull_requests/classify_paths.py` and aggregated into `PR CI result`:

- Triggers on changes under `meiva_meta_harness/desktop/rust_bridge/`,
  `meiva_meta_harness/cli/rust_client/`, `meiva_meta_harness/host_root/rust_supervisor/`,
  `.github/workflows/ci.yml`, `scripts/ci/pull_requests/classify_paths.py`, or
  `scripts/ci/rust_bridge_parity_check.py`.
- Dynamically discovers present runtime crates among those three paths (so diffs before the
  crates land skip toolchain setup cleanly) and reuses the SHA-pinned `dtolnay/rust-toolchain`
  and `Swatinem/rust-cache` actions from `.github/workflows/ci-app.yml`.
- Runs `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, `cargo test`, and
  `cargo build --release` for each present crate, plus:
  - `meiva_meta_harness/host_root/rust_supervisor/parity_check.py` when present;
  - `scripts/ci/rust_bridge_parity_check.py --binary ...` when `rust_bridge` is present.

CI entry points supply required host, clock and URL ports and the utility
checkout's workflow-presence fact. The commands root captures the process
environment only when an explicit mapping was not supplied; status probes never
discover another checkout implicitly. The CLI composes that fact from its source
root; the watcher uses CI_UTILS rather than the queried REPO_ROOT. The ledger path
is configurable data. Timeouts preserve failed-read and unconfirmed-write outcomes. Stdlib-only tools stay dependency-free.
