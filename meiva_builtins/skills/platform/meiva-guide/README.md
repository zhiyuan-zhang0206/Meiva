# Meiva Guide

`meiva_builtins/skills/platform/meiva-guide/` is the canonical guide package.
The Host copies it to `~/.meiva/skills/meiva-guide/`, where Meiva loads it; the open-standard mirror is
`.agents/skills/meiva-guide`. Host-global convergence projects the complete
package into the skill homes of the supported external clients present on the host.

## Audience and execution surface

Humans and external agents use the CLI; Meiva agents use applicable `meiva.*`
capabilities and the CLI through their shell. Schedules use the documented
surfaces available to their schedule identity. The root describes these entry
points, source-checkout references, and authority boundaries. It remains a map;
sub-skills carry executable procedures and their bundled resources.

## Task hierarchy

- `deploy`: acquire dependencies, initialize, and join a runner.
- `ops`: cluster lifecycle, settings, tracks, and releases.
- `troubleshooting`: what happened to an agent, machine or service around a time, read from the
  agent's timeline and the host's log file on the host that runs it.
- `operations`: health, incident triage, diagnosis, and recovery.
- `modification-layers`: route L1 installation, L2 skill edits, and L4 kernel
  contributions (L3, native plugins, is retired); built-in changes are L4.
- `packages` / `packages.install`: the skills load dir and the full
  discovery, approval, addition, verification, and judgment flow. The
  install skill's `references/sources.md` owns the shared map of skill
  publishers, MCP directories and providers, and prompt sources.
- `mcp`: MCP management.
- `agents`, `models`: agent concepts, configuration, and model choice.
- `cluster-data`: reading audit, telemetry, inbox, task, schedule and cost data through
  the supported entries, and read-only queries through `MEIVA_DB_URL` where none exists.
- `memory`: how an external agent finds and reads Meiva's shared Memory, and why
  it writes there only with the user's approval; design detail in
  `memory/references/design.md`.
- `schedules`: persistent work; [meiva-guide.schedules skill — NL → Scheduled Task](schedules/README.md).
- `external-agents`: external harness agents, remote external MCP channel-alignment rules, availability diagnosis, and published client skill directories;
  [meiva-guide.external-agents skill — External harness agents and client skills](external-agents/README.md).
- `external-bridge`: connecting a project or native-session agent into Meiva over MCP and the External Bridge, its workspace/memory/skills, and fleet collaboration.
- `workspace-cleanup`, `onboarding`: workspace disposal and first use/migration.

`meiva-workflow` owns work organization and general work evaluation.
`skill-creator` owns skill authoring and the evaluation contract.
`meiva-self-development` remains a project-local contributor manual. Guide
membership changes neither kernel contribution requirements nor user
authorization.

The shared skill evaluation contract lives once at
`references/evaluation.md`, within the complete externally published Guide
package. Skill Creator owns the methodology and links to that canonical file.
Its optional self-evolution replay path loads the separately available Meiva
capability by name; external Guide copies do not assume it is bundled.

Sub-skills load substantial conditional procedures on demand. `external-agents`
separates harness availability diagnosis and published client skill directories. Onboarding separates preference questions, intent branches, and
shared-memory note formats. `ops` separates resources and sessions; `operations`
separates diagnosis and authorized-rollout verification. Each entrypoint states
when to read the relevant reference.

## Consumers and distribution

Package and schedule draft endpoints load `meiva.skills.meiva_guide.packages.install`
and `meiva.skills.meiva_guide.schedules`. External copies use an independent
`<client>-<skill>` ledger — `<client>-meiva-guide` for this guide; legacy
deployment/user copies and their ledgers are preserved and are no longer
refreshed by this bridge.

- `docs/skills/external-agent-user-bridge.md` — built-in skills in external harness homes and their ownership
- `meiva_builtins/skills/README.md` — built-in catalog
- `meiva_meta_harness/cli/docs/cli.md` — CLI owner
