# Data-plane pooler and maintenance stop

## Pooler

PgBouncer starts after schema and group grants exist. Run
`meiva converge --pooler` on the gateway after deploying a release that changes
reloadable pooler settings. It applies the installed settings to the existing
local pooler. A regular restart that retains the application root and has no
pending migrations can skip data-plane completion.

The transaction timeout also bounds a linked backend that is waiting for a
client protocol message. The idle-transaction timeout starts only after the
backend reports an idle transaction. Keep direct maintenance on the direct
Postgres endpoint when it needs a longer transaction.

The reload allowlist follows [PgBouncer 1.25.2's changeable global settings](https://github.com/pgbouncer/pgbouncer/blob/pgbouncer_1_25_2/src/main.c#L262-L366).
Meiva also routes authentication and config path changes through replacement to
preserve revocation and file ownership. Removing a setting without an upstream
default requires replacement because PgBouncer reload otherwise retains its value.

Userlist changes require a fresh pooler because reload can still admit a removed
user who authenticated earlier. A missing reachable listener also requires a
fresh process. For a restart, convergence checks for attached backends and
waiting clients before it asks PgBouncer to pause. If a pause exceeds its
deadline, convergence closes the query connection and issues RESUME on a
separate, independently bounded admin connection. PgBouncer can process a
Postgres CancelRequest by resuming the pool while leaving the original PAUSE
query waiting for a completion reply. A server ErrorResponse gives a definitive
result for the PAUSE. An operator's existing pause stays in effect when the
server rejects another PAUSE.

The new configuration is published after the old pool exits. If the replacement
fails, convergence tries the previous INI once while holding the convergence
lock. Recovery requires unchanged userlist bytes, proof the replacement is
absent, and bindable previous endpoints. The failed update returns an error
even if the previous endpoint becomes ready. If convergence reports a busy
pool, resolve the open transactions and retry a gateway start that prepares the
data plane. Maintenance stop retains its own shutdown contract and can wait for
transactions during an intentional shutdown.

A pooler stop signals a recorded birth once (`_pooler_stop.OwnedPooler`): a birth that is already
gone, or whose pid another process now holds, is reported stopped and never signalled, and an
intent file that is not exactly the recorded shape (not JSON, not an object, wrong keys or types)
is one `RuntimeError` that retains custody.

Native maintenance-stop tests wait for both listener readiness and the daemon's
PID publication: an open port does not prove the PID file is complete. Their
bounded fixture wait accepts missing or empty publication while startup proceeds;
nonempty corrupt content fails immediately. The real exit and idle-client stop
contracts exercise a pending PID read and retain verified native cleanup custody.
The fixture captures the daemon's native birth before waiting for its listener;
cleanup signals and waits for that retained identity even when a refusal test
removes the pidfile. Deleting that publication never discards test cleanup custody.

Redis and the pooler are spawned with `base.native_process.child_env.filter_daemon_env`
over the environment the start shell was handed (the pooler's is the one its spec carries),
and the Postgres postmaster with `base.cluster.dataplane.pg_tools.pg_start_env` (the same set
plus the macOS locale fallback): the operator's PATH, home, user, temp dir,
timezone and locale only. The gateway login, write generation and API token
the boot pass delivered to `meiva start`, and the human secret and Redis admin
password `.env` gives it, never reach a data-plane daemon's environment.
Nothing the postmaster runs needs more.

Startup ordering is asserted as the plan `storage_plan.plan_completion` returns
(`../tests/instance/test_storage_plan.py`); the steps against a real database, the remote probes
and the status lines are in `../tests/bringup/`. The lifecycle tests retain the `meiva start`
caller dispatch contracts.

Pooler drain tests combine low candidate ports, actual listener custody and
retries to reduce reuse of a just-closed port. A free-port preflight is only an
observation at that moment; it cannot grant later exclusive ownership.

## Maintenance stop

`maintenance_stop.py` ends a unit's pooler, Postgres and Redis once its services have stopped.
It identifies every captured service first, then executes what `maintenance/plan.py` returns:
pooler, then Postgres, then Redis, with Redis saving unless the caller proved a final snapshot.
A missing pidfile or a refused port is not evidence of no local process, so
`maintenance/process_scan.py` also judges the process table from facts the shell read. A
process of this home that nothing recorded refuses the stop; another home's process is none of
its business (a sibling home's path may have this one's as a prefix); and a same-user
candidate whose working directory (for a pooler, its configuration file) cannot be read is
reported as unreadable, which refuses the stop with its pid instead of raising out of the
scan or passing, because proving that nothing unrecorded runs is what the scan is for.
`maintenance/report_lines.py` renders the clients still on the pooler and a Postgres
escalation for the operator and the stop journal.

The forced stop of a cluster's own instance (`bringup.stop_cluster_instance`, the `--mode force`
path) ends Redis with a bounded `redis-cli shutdown nosave` as its admin user (30 seconds; a
timeout reads as return code -1) and counts it stopped only when its port no longer accepts
connections, since neither the exit status nor an authenticated PING proves that. The home's
`redis-server` processes (name and working directory) are identified before the shutdown; a
listener that outlives it while one is alive is reported as that Redis still answering, and one
with none alive as a process other than this home's Redis holding the port. The stop fails either
way.

The shell tests start the real processes (`../tests/native_processes.py`: a pgbouncer under a
test home, a Redis on its data directory, a Postgres through `start_pg`); the decisions are
asserted as values in `../tests/pooler/` and `../tests/maintenance/`.
