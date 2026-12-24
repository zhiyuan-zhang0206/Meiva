# Meiva roadmap

The live, ordered list of what Meiva is going to build.

The point of this doc is the **buckets**, not a Gantt chart. An item's bucket
encodes *why it is or isn't being worked on now*, which is the thing that drifts
if it lives only in someone's head.

This folder is the **strategic capability/product roadmap**. The
[engineering plans](../README.md) track build-level work item by item; this tracks
what Meiva is *for* and what it builds next.

## Guiding principles (read before adding an item)

1. **Five-primitive reduction first.** Before anything becomes a framework/SDK
   feature, test it against the five primitives (MCP / skill / peer agent /
   inbound-event / LLM-composed Python). If any resolves it, the framework adds
   nothing — it is *already done by composition*, not a gap. This is why most
   "competitor ships feature X" observations are not roadmap items.
2. **SDK calls are synchronous and return fast.** The SDK surface is for quick,
   synchronous operations. Long-running or complex work does not get an async
   task mechanism inside the SDK — it goes into a separate Python script the
   agent runs (`meiva.shell.run_background`, or a script under `meiva.schedules`). Do not grow the SDK
   toward a job/queue/async-result API.
3. **Small core, minimal.** Every item is judged on whether it can later be
   removed as the model gets stronger. UI surfaces and skills are removable;
   the sandbox/persistence/wake substrate is not.
4. **The working loop: brainstorm -> fan out parallel directions -> converge.**
   Requirements are thought up first, split into a few directions run in
   parallel, then collected back. This holds at both levels today — human <->
   Claude and human <-> Meiva — and the large-scale-orchestration item
   ([`large-scale-orchestration.md`](large-scale-orchestration.md)) is just this
   same loop run by an agent over many agents. Framed as **current-capability-
   bounded**, not an eternal law: it is what today's agent strength affords, and
   it is expected to simplify as agents get stronger (removable, like
   everything else under principle 3).

## North stars — the biggest ambitions (not urgent, never forget)

Two, at different layers — the application is the ultimate "why," the capability
is how the system gets good enough to reach it:

| Layer | North star | Detail |
|---|---|---|
| **Application** | A multi-agent framework that autonomously runs an **online business / one-person company** and **makes money** — the thing people fake today by hand-managing a few Claude Code sessions, with no real framework underneath | — |
| **Capability** | **Autonomous self_evolution** — one machine (observe -> propose -> guardrail -> promote) over escalating targets: **gen 1** curates skill/memory *text* and files design issues against its own repo (the half competitors ship; buildable now, no sandbox gate) and **gen 2** rewrites the *codebase* itself (the deeper half competitors don't reach; gated on the sandbox + eval fuse) | gen 1 [`autonomous-learning-loop.md`](autonomous-learning-loop.md) · gen 2 [`self-code-evolution.md`](self-code-evolution.md) |

## Now — near-term build

| # | Item | Shape | Detail |
|---|---|---|---|
| 1 | **Task capture for evaluation** — keep a scoped task together with its success criterion | the intake half ships in the `meiva-workflow` skill (`align`, `define-goal`, `evaluate`); left: storing the result as a replayable case | [`evaluation.md`](evaluation.md) |
| 2 | **Docker isolation** — a disposable containerized Host | nothing in the repository starts one today; build it, use it for evaluation and self-evolution, promote on pass | [`docker-sandbox.md`](docker-sandbox.md) |
| 3 | **Controls over many agents** — stop a subtree, message a group, a Ctrl+K palette | the `/fleet` board these were planned for was removed on 2026-12-03; they need a new place, such as the agent list | [`large-scale-orchestration.md`](large-scale-orchestration.md) |
| 4 | **Import an arriving user's agent history** — a one-command demo that distills their Claude Code / Codex history into memory, so Meiva starts knowing their setup | demo script over the existing SDK (no framework code); its gate, a public repository, is met | [`../agent/import-existing-agent-history.md`](../agent/import-existing-agent-history.md) |
| 5 | **Autonomous learning loop (gen 1 of self_evolution)** — a weekly pass over what agents noticed, sorted into skills, memory, issues and PRs | the prompt section, trace mining and memory consolidation ship; left: the pass that joins them on a schedule, and pruning of skills. **Not** sandbox-gated | [`autonomous-learning-loop.md`](autonomous-learning-loop.md) |

#5 uses #1's success criterion as its grading rubric and adds captured tasks to the
replayable set. The orchestration *leader skill* is intentionally **not** here: it
emerges from real work, see its doc.

## Gated on the Docker sandbox landing

| Item | Why gated |
|---|---|
| Permissions / approval model | Token-auth + approval routing gain real defensive power only once code is confined. Before a boundary, any in-process check is bypassable, so it is pure cost. Builds *with* the sandbox, not before. Likely shape: **container-level capability boundaries, not per-tool allow/deny prompts** (the latter is the banned framework-babysit pattern). |
| Autonomous self-code-evolution (north star, **gen 2**) | Gated on the sandbox *and* the eval harness — an agent rewriting its own framework needs both a blast-radius boundary and an objective scorecard before the loop is safe to close. (Gen 1, the skill/memory-text learning loop, is **not** gated — it is "Now" #5; the fuse here is the *code* target only.) |

## Open-source / scale-out prerequisites (gate partly met, not scheduled)

The repository has been public since 2026-12-23. Each deployment still serves one
user, which is why these are not built. They become required when the project is
grown for adoption: the reasons are positioning, not architecture. Detail: [`open-source-prerequisites.md`](open-source-prerequisites.md).

| Item | Why it matters for adoption |
|---|---|
| IM ingress channels (Slack, Discord, WhatsApp, WeChat, …) | New users expect to reach their agents from the app they already use. |
| Provider fallback chain (DeepSeek -> Kimi/Qwen/Anthropic) | A public project cannot hard-fail when one provider is down; fallback becomes a real requirement, not a model-babysit. |

## Low priority / opportunistic

| Item | Status | Note |
|---|---|---|
| MediaGen skill | skill, not framework | No current need. When wanted: a skill carrying AIGC API templates (image/video/TTS) for the major providers — the only work is the templates. Pure primitive 2 + 5. |
| Session / transcript search | nice-to-have | The agent list shows each agent's label and activity, which answers most of "what was that agent doing". |
| Live mid-session model / effort switch | minor todo | A new model or effort takes effect through a restart (`meiva.self.restart(config_overlay=...)`), with no swap inside a turn. Pure ergonomics; not important. |
| `meiva doctor` (guided diagnose + fix) | minor todo | A guided check over the probes that already exist, only if onboarding friction ever surfaces. |

## Deliberate-no (permanent, architectural)

Not a backlog — these are decided. Listed so they are not re-litigated.

| Item | Reason |
|---|---|
| **Being driven by an editor over ACP** (Meiva does speak ACP to drive the Antigravity CLI) | Editor-driven agents are a sunset paradigm — agents are going native/top-level, which is exactly Meiva's positioning. Implementing the editor<->agent protocol would invest in the losing side. |
| Bespoke IDE/editor plugins (VS Code/JetBrains) | Same reason as ACP; Meiva is not an in-editor pair-programmer. |
| Voice / Talk / realtime audio | Low value for a web-primary detached-agent fleet. Reducible to an STT/TTS MCP if ever wanted, but declined by positioning. |
| Composer file-URL `@`-mention | The model is strong enough to locate files itself; current file-upload suffices. |
| Plan/Effort/YOLO **mode state machine** | A "mode" that is really a workflow is a skill, not framework state. Code-Mode is Meiva's single permanent mode. |
| In-tree browser (playwright/Selenium) | Chrome MCP already covers browser automation (primitive 1); keep the framework browser-agnostic. |
| Plugin marketplace / remote install registry | Distribution reduces to peer-agent self-provision (file-write + restart, fanned across machines by `spawn(machine=)`). Local-dir install is intentional. |
| Framework "babysit the model" surfaces — user-config lifecycle-hook dispatch, command parser/dispatcher, framework Goal-Mode layer, smart-approvals that "learn safe commands" | All collapse to existing primitives + the fail-fast stance. Building them re-introduces the framework-side dispatch the small-core charter rejects. |
