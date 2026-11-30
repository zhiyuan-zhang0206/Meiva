---
name: ops
description: "Operates Meiva cluster lifecycle and runtime sessions. Use when starting, stopping, enrolling, updating, releasing, or inspecting a cluster."
---

# Meiva Ops — Cluster Lifecycle & Maintenance

This sub-skill covers the operational verbs: starting, stopping, updating,
and understanding the cluster's runtime layout.

## Cluster / Unit / Machine Model

Hold this mental model once and the commands stop looking arbitrary.

- A **cluster** is one logical deployment. It owns its **own** Postgres + Redis
  instance (under its `$MEIVA_HOME`, on per-cluster ports), one outward gateway,
  one block of ports. Your peers and you live inside one cluster; you all see the
  same database and message bus.
- A **unit** is one install on one box, under its own home directory. A unit
  carries a set of **capabilities**: `gateway` (owns the data plane + the HTTP
  gateway) and/or `agent-runner` (runs agent processes). A single box usually
  carries *both*.
- A **machine** is a named box in the cluster. Most clusters are a single box
  (it carries both capabilities). The network posture is uniform — a single box
  is just the special case where the only reachable address is loopback, not a
  separate mode you switch on. Each machine carries a free-text description of
  what it is for, so when a task needs a capability your box lacks you read the
  other machines' descriptions (`meiva.agents.list_machines()`) and spawn a peer
  there.

## Data Plane Discipline

Each cluster owns its **own** Postgres + Redis instance under its `$MEIVA_HOME`
(on per-cluster ports), driven directly via `pg_ctl` / `redis-server` — not
shared brew/systemd services, and not one instance partitioned by database name.
`meiva start` ensures this cluster's pair is up (skip-if-running); `meiva stop` tears
it down. Because `meiva stop` (gateway role) takes this cluster's data plane down,
it stops the whole host's cluster; a worktree owns no cluster of its own.

Redis auth has two users, and confusing them is what turns an auth error into a
self-inflicted outage:

- `default` (admin) — its `requirepass` is the gateway-only
  `MEIVA_REDIS_ADMIN_PASSWORD`. It exists only to provision the runtime ACL user
  and run admin probes.
- the cluster's **ACL user** — your runtime identity (mirrors the per-cluster
  Postgres role), authenticating with its separate runtime password embedded in
  `MEIVA_REDIS_URL` and scoped to this cluster's keys + channels. It is
  **runtime-provisioned, not persisted**: only `requirepass` lives in
  `redis.conf`, so a bare `redis-server` restart brings redis back with the ACL user *gone*, and runtime connections fail with
  WRONGPASS / NOPERM until it is re-created.

So an auth error from inside your cluster is *the dropped ACL user*, not a
rotated password. The repair is `meiva start --all-services` (or this unit's own service selection) — it re-affirms the ACL user
idempotently. **Never restart redis (or Postgres) at the OS level to "fix" a
cluster auth error**: it drops the very ACL user that was failing, and on the
prod box it is a production outage. If that start does not converge, escalate
instead of experimenting on the data plane.

## Start / Stop / Status

```bash
meiva init ...  # once per home: record its identity (see `meiva init --help`); starts nothing
meiva start --all-services   # provision owned storage on the first start, and wait for the
              # selected root services to become ready (or --only-service NAME… /
              # --disable-service NAME…; the selection is never remembered)
meiva stop --yes --close-shell-sessions --stop-browser --stop-extras --keep-no-services --stop-infra --mode smooth --timeout 300 --no-message
              # normal drain, then a full local stop; durable data and agent IDs survive.
              # Every choice is explicit (a missing one exits 2, all listed): keep or close
              # shell sessions, keep or stop the browser and extras, --keep-service NAME…
              # or --keep-no-services, --mode smooth|force, --timeout, --message TEXT|--no-message,
              # --yes|--prompt.
              # --keep-infra instead of --stop-infra retains pg/redis; a pure runner takes
              # neither (drop it there). A stop also leaves a stand-down: the OS boot job
              # will not start this home again until an explicit `meiva start`, or until
              # --maintenance-for T runs out. Something that must come back at boot also
              # needs a recorded window (cli/commands/lifecycle/docs/stand-down)
meiva start --all-services   # after a stop, restore services and resume after readiness
meiva restart --all-services --close-shell-sessions --keep-browser --keep-extras --mode smooth --timeout 300 --no-message
              # stop then start in one command; pg+redis always stay up; the keep/restart
              # choices for shell sessions, browser and extras plus --message|--no-message are explicit.
              # `meiva restart --only agent-host --mode smooth --timeout 300 --no-message` bounces agent-host alone
meiva status    # check status (includes the pg/redis view)
```

For coordinated downtime and recovery, use the shared
`docs/conventions/operations/graceful-maintenance.md` in the Meiva source checkout.

**Bring-up ordering is strict.** Agent processes are never started directly —
they are always created through the gateway (`POST /api/keyed/v1/agents`, which
`meiva.agents.spawn` / the frontend / `scripts/entrypoints/agent.py` all share). So
**start the gateway first, then start agents**; a spawn issued before the
gateway is up has nowhere to land.

### Cluster sub-commands

```bash
meiva cluster status                    # full multi-machine roster
meiva cluster destroy --stop-mode smooth --stop-timeout 300   # decommission this host's cluster: stop + deregister its
                                      # OS-scheduled jobs + mark the home detached. Needs a
                                      # terminal; you type the home path (no flag skips it)
                                      # add --drop-db to also remove its pg/redis data dirs
```

### Split deployments

A pure agent-runner on another box **enrolls** into an existing cluster instead
of birthing one of its own — it inherits the cluster's identity (db / redis /
channels) from the gateway:

```bash
# on the gateway: seal the unit's database capability (prints its key once)
meiva cluster db-authority issue-unit --machine <NAME> --home <runner $MEIVA_HOME> --out <NAME>.bundle
# on the runner, with the bundle carried over:
printf 'Capability transport key: ' >&2
IFS= read -rs MEIVA_DB_CAPABILITY_KEY
printf '\n' >&2
export MEIVA_DB_CAPABILITY_KEY
meiva init --serve-agent-runner --no-serve-gateway --gateway-url <URL> \
  --machine-name <NAME> --machine-host <HOST> --db-capability <NAME>.bundle
unset MEIVA_DB_CAPABILITY_KEY
meiva start --all-services
```

The sealed bundle carries the active write generation's runner login (it
inherits the least-privilege `meiva_runner` group) and machine API token, bound
to this machine and home and installed into the runner's private
`$MEIVA_HOME/db-authority/`. `meiva init` presents that API token to the gateway's
authenticated `/api/bootstrap`, which returns the cluster's configuration (the
credential-free database endpoint, the Redis URL with its runtime ACL password,
channels). The runner never holds the gateway's human cluster secret; the
gateway's schema owner never logs in, and its Redis-admin credential stays
gateway-local. `--machine-host` is the runner's own reachable address (how the
gateway dials back to its ops server) and is **required**. The runner starts no
gateway process of its own; it needs network reachability to the gateway and
its capability bundle. A later bundle (a fresh expiry, a rotated telemetry token) is
installed on the stopped runner with `meiva cluster db-authority install-unit
<NAME>.bundle` before `meiva start`.

## Update and recover

A production cluster runs every unit from its own source checkout and is updated
by stopping every unit, switching every checkout and starting again:
`meiva update run` completes that sequence and verifies the cluster.
Use separate `down` and `up` commands only for intermediate release work or
recovery; each half is idempotent. See the runbook's "Updating a networked cluster
in source mode". A result from anywhere else does not replace CI, review or
operator authorization for production.

An authorized agent can schedule a complete update from its shell with
`meiva update run --at +5m --source agent:<id>` plus every ordinary explicit
update choice and `--message TEXT` or `--no-message`. Human initiators pass
`--source user`. Submission validates and prestages while the cluster serves,
warns currently running peers, and prints the durable operation record.
`meiva update status RECORD` inspects it; `meiva update cancel RECORD` cancels
its pending OS timer. Keep the operator checkout and interpreter outside the
serving checkouts and retain them through completion.

Linux systemd / macOS launchd owns the attempt outside the agent process tree.
Finish the initiating turn before the deadline. At the deadline any running
agent aborts the update before stop; the initiator and busy agents receive the
busy list. A successful down/switch/up sends its result to the recorded agent
initiator after gateway recovery and verification. User initiators inspect the
record and log. There is no automatic retry. Direct synchronous updates still
require a plain login shell or OS-owned job.

Related local commands:

- `meiva restart` restarts this home's application through its ordinary lifecycle; name its scope (`--only agent-host` or a start selection) and every keep-or-restart choice.
- `meiva converge` applies development host wiring.
- `meiva status` and `meiva cluster status` provide observations, not permission to
  update the cluster.

## Update safety discipline

- **Merge is not runtime health.** Require repository review and CI, a fixed
  target, verified recovery evidence and operator authorization for production.
  Verify the selected service roster and representative agent progress after
  activation. Skipped checks are not successful checks.
- **Retain executing code.** Never change the checkout, interpreter or libraries
  underneath a serving process: `down` stops every unit before it switches a
  checkout.
- **Recover by rerunning the half.** After a failure, fix the cause and rerun
  the whole half; both are idempotent. Unknown custody or a host whose last stop is not a
  completed one needs diagnosis, not raw signals or hand-edited state.
- **Inspect the running implementation first.** A new mechanism cannot protect
  the deployment that introduces it. Respect any explicit CI-only or
  no-local-cluster constraint.

## Resource Oversight (the SRE loop)

Read [resource diagnosis](references/resources.md) when investigating host or
data-plane pressure. Identify the consumer and compare deployment thresholds
before acting; readings alone do not authorize a production change.

## Sessions

Read [sessions](references/sessions.md) when inspecting session names, logs,
environment forwarding, or shell survival. Shell sessions can continue between turns. `meiva agents release <id> [--hide]`
closes the targeted agent's sessions.
