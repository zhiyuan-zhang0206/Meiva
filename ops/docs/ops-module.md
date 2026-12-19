# Ops module

`ops/` holds operator-side data models, decisions and session/shell operations;
the shell effects in `ops/cluster_status/sessions.py` run through the session
backends. The import boundary is `base < ops < {gateway, cli}`.

| Responsibility | Current implementation |
|---|---|
| Host snapshot model | `ops/cluster_status/` — `ClusterStatus`, `assemble_status(StatusFacts)`, the serving-gate reason and session/shell listing helpers |
| Persistent shell operations | `ops/cluster_status/shell_plans.py` and `sessions.py` — decide from values which shells an operation targets and capture or kill through the service; unknown ownership never authorizes a kill or spawn |
| Private production files | `ops/private_files/` — read-only verifier of the registered files; `verdicts` and `report` judge and render what the shell found |

Each package door is the module it grew from; module names never repeat the
package name. `ops/private_files/` owns the private-file verifier and its
`manifest.json`; its operator entry point is `python -m ops.private_files`.

## Host snapshot shape

`ops/cluster_status/report.py:assemble_status` takes a frozen `StatusFacts` and
returns `ClusterStatus`: capability flags, session counts and agent groups, and
the paused/serving-gate verdict with its reason. `model.py` holds the pure value
types; `listing.py` and `sessions.py` own the effectful session listing and
shell operations. The package tests live in `ops/cluster_status/tests/`.

## Deployment and lifecycle

Hosts are deployed by the agent-host deployer
(`python -m scripts.host_ops.host_deploy`, implementation in
`services/agent_runner/host_deploy/`). It stages releases, derives and installs
the host plist, copies the release entrypoints, and reloads the installed launchd
units it discovers; web and sidecar plists are installed outside this repo. The
agent host settles its own running turns on SIGTERM; see
[graceful maintenance](../../docs/conventions/operations/graceful-maintenance.md).
