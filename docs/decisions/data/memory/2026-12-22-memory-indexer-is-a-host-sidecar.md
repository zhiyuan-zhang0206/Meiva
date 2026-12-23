# The memory indexer is an ordinary Host sidecar

## Context

The memory pool belongs to the machine, and every harness searches it. `memory-search`, which holds the
index, was already a Host sidecar in the Meiva Meta-Harness (MMH). The indexer that fills it lived in the
Meiva Harness (MH) and ran as `meiva-harness memory-indexer`, for one reason: it used the MH model
catalog to put a price in a log line. The cost of that line:

- A machine without MH had no index, although Claude Code, Codex and Antigravity search memory too.
- The indexer was the one sidecar outside the unit-spec table. Two deploy tools each carried their own
  code to render, check and restart it, and a Host update neither rendered nor restarted it.

## Decision

The indexer lives in `meiva_meta_harness/derived/memory_indexer/`, beside `memory-search`, and is one
more row in `host_deploy/plist.py:SIDECAR_MODULES`. The Host release renders, checks, restarts and
stops it like every other sidecar. Its launchd label, launch flags, health port and index stay the same.

MH has no memory indexer, and `harness install` starts no service.

Each embedding call logs its text and token counts. It no longer logs a price.

## Alternatives rejected

- **Keep the indexer in MH and let the Host start it.** Memory on a machine would still depend on one
  harness being installed.
- **Move the model catalog into a shared package.** A large move for the price in one log line. The
  indexer wrote to no usage ledger, so no usage report ever contained that price.
- **Merge the indexer into `memory-search`.** One process fewer, but a slow or stuck embedding pass
  would then share its fate with search. This move does not need it.

## Consequences

- A Host update now restarts the indexer. Its first patrol compares content hashes and embeds only what
  changed.
- The indexer runs on the machines whose `host.json` has `deploy.sidecars.memory-indexer`. An update
  removes an installed indexer that has no entry there.
- `harness install` used to create the indexer's LaunchAgent on a machine that had none. Now the Host
  update does, as for every other sidecar.
