# Host configuration topology: launch facts from their owner, no `.env` plane

## Context

Station 4 of [the five-station architecture](../../2026-12-17-five-station-post-pg-architecture.md)
retires `base/config`. After the remote fetch was removed, each process on a host still
boots configuration by itself. Most Python processes load a home's `.env` through `ConfigBoot`,
`boot_process_environment` or `load_meiva_env`, then parse it with the 14 `BaseSettings` domains
(323 `MEIVA_*` aliases). Nothing writes that `.env`: the config panel and `meiva config set` are
gone. Meanwhile the facts a running host acts on live in `host.json` (static bootstrap) and in
`state/host.db` / `agent.db`.

So one fact can have several sources:

- the memory search URI is in `host.json`, in an environment override and in the fleet
  configuration;
- the browser CDP port is derived twice;
- the timezone has four sources;
- per-agent defaults come from the registry for 6 fields and from a home's `.env` for the rest.

The host even injects placeholder values (`MEIVA_GATEWAY_URL`, `MEIVA_TIMEZONE=UTC`) to satisfy
a child's legacy boot. In addition, an SDK process that a harness CLI starts gets no
`MEIVA_HOME`. It therefore reads the legacy `~/.meiva/.env`, not the host home.

## Decision

Each owner of a fact keeps its source of truth. The host is the outer communication layer, and
consumers translate rather than duplicate.

- **One authority per fact.**

  | Facts | Authority |
  |---|---|
  | Fleet layout | the fleet configuration (deploy input) |
  | Node bootstrap | `host.json`, which only deploy tooling or the operator writes |
  | Agents, their settings and runtime state | `host.db` / `agent.db` |
  | Secrets | 0600 credential files named by `host.json` |
  | Every other tunable | a constant in the owning module |

  A tunable goes in `host.db` only for an explicit operator use case that comes with a CLI to
  change it. It never goes in `host.json`.
- **Explicit inputs.** A launcher hands each child a closed launch spec built from those
  authorities: argv for launchd units, the request file for an exec child, and an allowlisted
  environment for a harness CLI. A fact that can change during the child's life, or that the
  host owns per call, is asked over the host SDK socket (`HostCapabilityService`). No process
  reads a `.env`.
- **Translation.** A third-party consumer gets a host fact in its own vocabulary, for example
  `TZ` or a provider credential variable. The fact is not copied into a parallel Meiva name.
- **Timezone.** The system timezone is the authority. A schedule carries its own timezone.
- **Removal.** `base/config` is deleted entirely. That includes `ConfigBoot`, the `settings`
  facade, the domain `BaseSettings` classes, `config_lite_table`, `dotenv_boot` and
  `boot_process_environment`. Raw input is validated at the boundary that owns it (`NodeConfig`
  and the registry models), and defaults move to the module that uses them.
- **Ratchet.** `scripts/lint/config_plane.py` counts the remaining readers of the old plane. A
  count may only shrink.

## Alternatives rejected

- **Move each `settings` reader to `XxxSettings.from_environment(env)` and keep the typed
  classes.** This deletes the singleton but keeps the plane. Each call site re-parses the same
  unowned `.env`, the 323 aliases remain an implicit override contract, and each site is touched
  again when its process gets a real launch spec. The migration is stopped where it stands.
- **Keep a minimal typed `Settings` core for defaults and validation.** Defaults belong to their
  module. Validation belongs to the boundary that receives the input. A shared env-alias
  registry is exactly the parallel plane this decision removes.
- **Keep `.env` as an operator override layer.** It has no writer, no report of which keys are
  in effect, and it differs per home. An operator-tunable value that needs to exist gets an
  `host.db` row and a CLI instead.
- **Keep the frozen/live lifecycle and `birth_config`.** No production caller passes a birth
  map: the exec launch, the harness attachment and the snapshot readers always see `None`. The
  per-agent facts a host acts on are registry columns.

## Consequences

- A value that reached a process only through a `.env` changes when that reader goes. Before a
  reader is removed, every host's `.env` key names are inventoried, and any key still in
  effect is moved to its new owner.
- A rollback flips `current` without re-rendering units, and `NodeConfig` refuses unknown keys.
  A new `host.json` key or unit argument therefore lands expand-first: a release that accepts
  it ships before any release that writes it.
- The exec child gets its settings resolved in its request file. Its pydantic-free constraint
  then holds by construction instead of through the lite boot machinery.

Later: [a start applies `host.json`](2026-12-25-the-release-that-runs-makes-its-services.md), so going back
a release makes its own units again.
