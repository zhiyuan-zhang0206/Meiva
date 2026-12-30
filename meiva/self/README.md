# meiva.self — Agent Self

## What it is

`meiva.self` provides agents with self-control and identity information—who you are, which machine you are on, and how to manage your lifecycle.

## Core API (core SDK)

### Identity
- `AGENT_ID: UUID` identifies this Agent.
- `WORKSPACE: Path` stays anchored to the Agent when the current directory changes. Reading it
  requires a local Agent workspace.
- `MACHINE_SPEC: MachineSpec` — `MachineSpec(name, description)`, a NamedTuple (still unpacks as `name, description`) for the current machine; `description` is free prose, empty if unset. `MACHINE_SPEC.name` is the current machine name and the default for `meiva.agents.spawn(machine=...)`.

Both machine values resolve lazily from the bound `MeivaContext.machine`. A bare SDK
process without a context rejects these reads. An explicitly bound context can
supply a machine without an agent, built-in features, a database or execution state; a
context without its machine owner fails at first machine use. Attachments either
own an independent identity or borrow and restore the prior context's exact one.

### Lifecycle
- `attach(path, label=None)` — Look at any local media file yourself (user uploads, screenshots, downloaded or generated images — not only files generated this turn). The file is read when the current `execute_code` call finishes and the media message is appended right after its result, so the model sees it on its next step in the same turn ([Tool Execution — Fault-Isolated Code Execution](../../meiva_harness/agent/graph/exec/docs/exec.md)); it stays in the conversation. The choice against [`meiva.understand`](../understand/README.md): attach puts the pixels in the agent's own context (it sees them, they keep costing context); `understand` has a separate model answer in text and keeps the context small. Gated by the model's media capability: a text-only model has no attach contract at all (SDK docs omit the member, the call raises), and a file whose modality the model's attach set excludes is rejected at registration with the allowed set — never a silent text-note delivery. Limits are 20 MiB per file, 8 files, and 48 MiB per turn. Meiva Harness only: an external harness agent has the CLI's own read tools, so its help omits the member and the call raises, naming them.
- `compact(summary) → NoReturn` — Replace entire conversation history with summary, irreversible. First write durable state to MEMORY.md + shared memory pool, then write summary (first person, covering Requests/Progress/In flight/Dead ends/Pitfalls/Verbatim tail). Meiva Harness only: on an external CLI harness the help omits the member, and the call raises and points at the `/compact` composer command, which runs the CLI's own compaction.
- `restart(message, config_overlay=...)` — Queue a switch to a different harness at your current
  turn's end. Give the next harness a catch-up letter in `message` and set `harness`,
  `llm_model` and optionally `reasoning_effort` in the overlay. The Agent Host SDK validates
  the target before it queues the request. See [Switching harnesses](../../mmhr/docs/agents/harness/harness.md#switching-harnesses).

Change the model, harness or reasoning effort for subsequent turns with
`meiva agents configure <id> --model <model> [--harness <harness>] [--reasoning-effort <effort>]`;
`--clear` restores the birth configuration.

## Implementation

The self SDK reads identity and settings from its bound context. Compaction uses
`meiva/self/lifecycle_plans.py` for notice text and `meiva/self/plans.py` for
its inbound row; harness rules live in `meiva/sdk_surface/context/process/model/identity_plan.py`.

## Role label

An agent's role label is given by its spawner (`meiva.agents.spawn(..., label=...)`); peers find it
with `meiva.agents.list_agents(query=...)`, and it is stated in the agent's own agent-ID context
note at every window establishment. An external harness sets its own label with the host MCP
`set_label` tool.

## Key Dependencies
- [Agent Lifecycle](../../meiva_harness/agent/docs/lifecycle.md) — runtime implementation of restart
- [Environment Variables](../../meiva_harness/agent/docs/env-vars.md) — AGENT_ID environment variable passing

## Notes
`compact()` is irreversible—original conversation history is permanently lost. Must first write critical state to personal memory (workspace `memory/`) or workspace files before calling.

`meiva.self.timeline()` reads the Agent’s full recorded timeline across harnesses.
