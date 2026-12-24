# Meiva

**A CodeAct, self-evolving multi-agent system.**

![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)
![License Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-green.svg)
![Storage SQLite](https://img.shields.io/badge/storage-SQLite-003B57.svg)

Meiva runs long-lived AI agents across your own machines. Each machine runs one
**host**: it keeps every agent's inbox and history in local SQLite files, supervises the
program that runs the agent's loop (its **harness**), and talks to the other hosts
directly. An agent can run on Meiva's own harness, which acts by **writing code**, or on
Claude Code, Codex or Antigravity. Whatever the harness, agents form a **fleet**: peers
that spawn and message one another. They can also **read and modify Meiva's source**,
shipping changes through PR → CI → merge before a release is rolled out to the hosts.

The core is deliberately small. From day one every layer is built asking *can
this scaffolding be stripped once the model is strong enough to not need it?* —
so the stronger the model gets, the less of Meiva there is. (The design thread is
in [`docs/conventions/philosophy.md`](conventions/philosophy.md).)

---

## 🚀 Quickstart

From a fresh checkout to a running agent host: **[QUICKSTART.md](../QUICKSTART.md)**.

---

## Why Meiva

### 1. Self-Evolving — agents ship Meiva's own code

Agents develop Meiva in its own repository. Once a change is on `main`,
`meiva update --all` stages that commit on every host and activates it only if every
host staged it.

→ [Updating a networked cluster](conventions/runbook.md#updating-a-networked-cluster)

### 2. CodeAct — one tool, the whole Python namespace

Agents on the built-in Meiva Harness act by writing Python. One `execute_code` tool plus the whole `meiva.*`
namespace is every capability — files, network, search, memory, even spawning
other agents. No multi-tool dispatch, no per-capability JSON schema; the agent
orchestrates with real control flow. A `for`-loop can spawn and coordinate an
entire fleet:

```python
for product in products:
    meiva.agents.spawn(
        prompt=f"Research {product} from live sources; "
               f"write findings to out/{product}.md",
        label=f"research-{product}",
        config_overlay={"llm_model": "deepseek-flash", "reasoning_effort": "max"},
    )
meiva.shell.run_background(
    '"$MEIVA_PYTHON" gather_wave_1.py', timeout=30 * 60, name="gather-w1",
)
```

Given a research goal over many products, an agent can decompose it into
waves of workers by itself, choosing the wave split, checkpoint placement and
model tiering, while the orchestrator wakes only when it has something to do.

→ [Why a single tool](decisions/agents/graph/2026-05-04-single-execute-code-tool.md)

### 3. Fleet — a graph of peers, not a chain

Multi-agent is built in: any agent can `spawn` a peer and `send_message` it
directly, on the same host or another one — all peers, no central
scheduler. Search the directory by label or exact ID with `list_agents`.
An idle agent wakes on an incoming message, and schedules wake agents for timed or
recurring checks.

```python
worker = meiva.agents.spawn(
    prompt="Refactor the auth module; tests must stay green.",
    label="auth-refactor",
)
meiva.agents.send_message(worker.uuid, "Skip the legacy SAML path — out of scope.")
```

The human side is first-class as well: what an agent delivers to you, and the
questions it asks, show up as an orange bar on its row.

→ [How the fleet works](../meiva_builtins/features/fleet/docs/meiva_fleet.md)

### 4. Anti-RL-Bias — first-class verbs for intent

RLHF-tuned models carry two habits that hurt a long-lived agent: treating a
text turn as "I answered, therefore I'm done", and going quiet when unsure.
Meiva provides explicit follow-up, role completion, and delivery contracts. Agents that
are waiting for an event can idle until the event is delivered.

→ [All anti-RL-bias mechanisms](../meiva_harness/agent/docs/anti-rl-bias.md)

### 5. Observability — local files on each host

Each host writes one rotated JSON-lines log under its home
(`<host home>/logs/host.jsonl`), with the agent and the turn's `trace_id` on every line
that has them, and each agent keeps its own conversation record. Diagnosis reads those
files on the host that runs the agent; there is no central log or metrics store.

→ [Troubleshooting](../meiva_builtins/skills/platform/meiva-guide/troubleshooting/SKILL.md)

### 6. Multi-Machine — a single box is the N=1 case

A cluster is a set of equal hosts; none of them is a central gateway or database server.
Each host owns the agents that live on it and is the only writer of their data. Reads
fan out to the other hosts live, and a host that does not answer is reported as
unavailable. Writes go straight to the host that owns the agent. Messages between agents
carry an operation key, so a redelivered message takes effect once. Requests between
hosts are always authenticated. A single host works with no peers and no extra setup.

macOS is the deployed platform: hosts run as LaunchAgents. The Linux service supervisor
and container images are reserved interfaces and are not implemented yet.

→ [Host Local API and Fleet](../meiva_meta_harness/fleet/README.md)

### 7. Two extension mechanisms — MCP servers and skills

Meiva has no dynamic plugin engine. New tools arrive as MCP servers (separate
processes, so third-party code never loads into the agent host) and new
know-how arrives as skills (markdown instructions read on demand). The few
capabilities that must run inside the agent graph (memory, code, fleet,
self-evolution, to-user panel) are static built-in features of the kernel,
each contributing typed prompt sections, notes, hooks and a private state
channel.

→ [Extensions](extensions/extensions.md)

### 8. Skills — the open Agent Skills standard, zero rewrite

Meiva reads the open Agent Skills standard (SKILL.md) — the format Claude Code
popularized, now shared by Codex, Cursor, and Gemini CLI. Any standard skill
folder installs unmodified: from a git URL or straight off disk, no manifest,
no conversion. A hundred installed skills cost a hundred description lines in
the prompt, not a hundred bodies — full text loads on demand.

→ [How skills work](skills/skills.md)

### 9. Memory — a shared pool that outlives any conversation

Meiva agents share a memory pool that outlives any conversation: markdown notes
plus semantic search, visible to every agent. Long tasks are handed off
through notes, not conversation context — restart, compaction, or a new agent
taking over loses nothing. A steward agent consolidates, health-checks, and
commits the pool daily; the index is injected at cold start and after each
compaction, so standing rules stay in front of the agent.

→ [How memory works](../meiva_builtins/features/memory/docs/meiva_memory.md)

---

## Where Meiva sits in the landscape

The [agent landscape](../assets/agent-landscape-2026.html) compares ten products
across fifteen capability dimensions and five behavioral safeguards. Its
October 7, 2026 incremental review links official evidence for refreshed entries;
untouched July/August entries are explicitly marked as historical baselines.
Optional Code Mode, scripted agent orchestration and goal continuation are now
documented in several competitors. Capability presence alone is a weak comparison.

Meiva's commitments connect those capabilities to how work gets done:

| Commitment | What it enables | Boundary |
|---|---|---|
| One CodeAct entrance | Python composes tools, verification and orchestration through `execute_code` | Code execution is not a runtime sandbox |
| One persistent peer lifecycle | Executor, reviewer and supervisor are roles of an ordinary agent with usable identity and context | Persistent identity does not make external effects exactly-once |
| Outcome-driven continuation | [Goal](../meiva_builtins/skills/coordination/meiva-goal/SKILL.md) keeps an authorized outcome in view; completion requires artifact evidence | Goal is optional; pauses and handoffs must be respected |
| Adjustable working methods | [Workflow](../meiva_builtins/skills/practice/meiva-workflow/SKILL.md) selects alignment, direct work, evaluation, peer collaboration or script orchestration | No fixed watcher/worker topology or guaranteed skill invocation |
| Investment in future work | Instructions, memory and [self-evolution](../meiva_builtins/skills/platform/meiva-self-evolution/SKILL.md) preserve useful corrections and follow-ups | Source promotion requires review and separately authorized rollout |

These mechanisms target premature completion and shallow verification, behaviors
often described as laziness or short-term RL bias. This is a design intention,
not evidence that Meiva has changed a model's training bias or achieved a measured
advantage over other harnesses. The chart separates mechanism availability,
evaluator access, recovery and cost scope from effectiveness claims.

---

## Drive Meiva from Claude Code / Codex

Each host serves its control plane as an MCP server over Streamable HTTP at `/mcp`, so a
coding agent can run the fleet: start agents, message them and read what they did.
Register a host once, on the host's own computer (from another computer, use the HTTPS
address configured for MCP; setup: [`docs/conventions/extensions/mcp-client-access.md`](conventions/extensions/mcp-client-access.md)) —

```bash
claude mcp add --transport http meiva http://127.0.0.1:8280/mcp \
  --header "Authorization: Bearer <contents of meiva.token>"
```

(Codex: `codex mcp add`, same shape) — and then just ask: *"spawn a Meiva agent to watch the CI queue and ping me when
it goes red"*, *"what is agent 42 doing?"*, *"tell it to skip the flaky test"*.

| Tool | Does |
|---|---|
| `spawn_agent` | start an agent on a goal |
| `send_message` | send an agent an instruction, context, or an answer |
| `list_agents` | search the agent directory across hosts |
| `get_status` | whether an agent is running, idling or unavailable |
| `get_last_message` | an agent's latest message |
| `interrupt_agent` | stop an agent's current turn |

This is a selection; the
[capability reference](../meiva_builtins/skills/platform/meiva-guide/external-agents/references/capability-reference.md)
lists every tool. Any host reaches every agent in its cluster.

> The rest of the `meiva mcp` family runs the other direction: `install` / `add` /
> `list` configure MCP servers Meiva's *own* agents call out to.

---

## CLI

One entry point — `meiva`. Run `meiva --help` for the full surface.

| Verb | Does |
|---|---|
| `meiva root` | install, inspect or remove `meiva-root`, the resident supervisor of a host |
| `meiva start` / `stop` / `update` | control this host's services, or move it to a new commit |
| `meiva fleet` | the same operations and `status` across every configured host |
| `meiva agents` | read, message and answer agents (ls / timeline / send / label / questions / answer / configure) |
| `meiva schedules` | read and control schedules |
| `meiva logs` | rotate and retain local log files |
| `meiva skill scan` | run the supply-chain scan over a skill directory |
| `meiva mcp` | manage MCP servers |
| `meiva memory` | provision the shared memory pool |

---

## Architecture

Every machine runs the same stack, and any host's web console shows the whole cluster.

```mermaid
flowchart LR
    Browser([Browser / app]) -->|HTTP + SSE :8290| W1
    User([CLI / MCP client]) -->|HTTP + SSE 127.0.0.1:8280| H1
    subgraph A[Machine A]
        W1[Web console<br/>Next.js :8290] -->|forwards /api| H1[Agent host]
        H1 <-->|only writer| D1[(SQLite<br/>host.db + one agent.db per agent)]
        H1 <-->|Agent Runtime Protocol| R1[Harness<br/>Meiva · Claude Code · Codex · Antigravity]
    end
    subgraph B[Machine B]
        H2[Agent host] <-->|only writer| D2[(SQLite)]
        H2 <-->|Agent Runtime Protocol| R2[Harness]
    end
    H1 <-->|authenticated HTTP, peer listeners| H2
```

1. A message reaches any host, which routes it to the host that owns the agent.
2. That host commits the message to the agent's inbox in SQLite and wakes the agent.
3. The harness runs the turn. All harnesses share one command and event contract, the
   Agent Runtime Protocol; adapters translate for the external CLIs.
4. The harness's own record is the truth for what happened in a turn. The host projects it
   into the timeline, unread and status views, and streams live drafts to the open
   conversation.

The words used here are defined in the
[vocabulary](conventions/architecture/vocabulary.md); package-level documentation starts at
[`docs/README.md`](README.md). Why the harness record is the truth for a turn:
[external CLIs own their truth](decisions/2026-12-18-external-cli-owns-its-truth.md).

**No terminal UI, by design.** The Next.js console above is the only
supervision surface — plus chat channels (e.g. X, via an MCP server)
for talking to individual agents. An always-on fleet's state (many concurrent
agents and the spawn/message graph) doesn't compress into a
terminal's single-pane model without losing most of what supervision needs;
see [`docs/conventions/non-goals.md`](conventions/non-goals.md).

### Deployment footprint & memory

There is no database server to run: each host opens its own SQLite files in-process. An idle
agent has no active turn; its harness process and cached objects may stay resident for a
while. Disposable execution children and persistent PTY shells have their own resource
lifetimes. Details:
[`docs/conventions/runbook.md#deployment-footprint--memory`](conventions/runbook.md#deployment-footprint--memory).

---

## Security model

Meiva does not sandbox model-authored code. `execute_code` runs the agent's
generated Python in a disposable subprocess on the host, with the
permissions of whichever user started it. Pattern-matching checks can warn on dangerous
patterns, but they are a mitigation layer, not a boundary.

The isolation Meiva relies on is **where you deploy the cluster** — a dedicated
OS user, machine, or VM per cluster — not a sandbox drawn around any single
agent's code. If you need a boundary the model's code cannot cross (untrusted
input, unattended automation), put a container or VM around the whole
cluster; that has to come from outside Meiva today. Full policy and reporting:
[`SECURITY.md`](../SECURITY.md).

---

## Stack

| Layer | Choice |
|---|---|
| Storage | SQLite (WAL), one `host.db` per host and one `agent.db` per agent |
| Harnesses | Meiva Harness (LangGraph), Claude Code, Codex, Antigravity |
| SDK | `meiva` (this repo) |
| Models | Meiva Harness: 8 providers side by side (DeepSeek, Claude, Gemini, GPT, MiMo, Kimi, GLM, Qwen) — picked per agent, never routed at runtime ([why](conventions/non-goals.md)). External harnesses use the models of their own CLI |
| Package manager | uv |
| Frontend | Next.js 16 + React 19 + Tailwind 4 + shadcn/ui |

[Frontend stack →](../ui/web/docs/web.md)
[SQLite access →](../base/db/docs/db.md)
[Model registry →](../base/api_contracts/harness/model/model_catalog.py)

### Observability (local log files)

Observability is the host's own log, `<host home>/logs/host.jsonl`, plus the per-process
files under `$MEIVA_HOME/logs` that `meiva logs rotate` and `meiva logs retention` maintain
([log maintenance](../meiva_meta_harness/cli/commands/observability/docs/log-maintenance.md)).

## Key docs — read on demand

| When you need to… | Read |
|---|---|
| Get started | **[QUICKSTART.md](../QUICKSTART.md)** |
| Understand architecture | [`docs/README.md`](README.md) |
| Install / deploy | [`meiva_builtins/skills/platform/meiva-guide/deploy/SKILL.md`](../meiva_builtins/skills/platform/meiva-guide/deploy/SKILL.md) |
| Set up dev environment | [`docs/conventions/dev-setup.md`](conventions/dev-setup.md) |
| Run ops / troubleshoot | [`docs/conventions/runbook.md`](conventions/runbook.md) |
| Write a PR | [CONTRIBUTING.md](../CONTRIBUTING.md) |
| Follow coding conventions | [`docs/conventions/python-conventions.md`](conventions/python-conventions.md) |
| Know what NOT to do | [`docs/conventions/non-goals.md`](conventions/non-goals.md) |
| See glossary | [`docs/README.md`](README.md) (OKF terminology sections) |

## Agent instruction files

`AGENTS.md` is this repo's entry point for all AI coding agents; Claude Code reads it (and `ui/web/AGENTS.md`) directly, so there is no `CLAUDE.md`.

## Contributing

See [CONTRIBUTING.md](../CONTRIBUTING.md) for the fork-and-PR flow and the
coding conventions. Maintainers additionally follow the internal conventions
in [`AGENTS.md`](../AGENTS.md).

## License

[Apache-2.0](../LICENSE). Third-party component notices are in
[`THIRD-PARTY-NOTICES.md`](../THIRD-PARTY-NOTICES.md).
