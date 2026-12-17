# meiva-workflow skill — Choose how to work

## What it is

`meiva-workflow` is the entry skill for choosing and adjusting how to work. Load it
for non-trivial, ambiguous, consequential, sustained, or parallel tasks. Its
selection dimensions are independent; loading it does not require an interview,
a written plan or sustained goal supervision. Parallelize independent work, and delegate slow or high-noise steps even for a
single serial task when keeping a live human session responsive or a
coordinating context clean; choose fork, fresh spawn, or a suitable available
peer by context. Short, tightly coupled work can execute directly with
appropriate evidence.

The user supplies intent, preferences, and authority. Both human and agent
factual beliefs need calibration against evidence. Agents investigate and
choose routine methods, asking about unresolved material trade-offs in terms of
outcome, cost, speed, verification, or autonomy. For multi-step, cross-surface,
visual/UI, or deliverable-ambiguous work, agents proactively propose a compact
goal contract (`define-goal`) and close with independent environment
verification (`meiva-goal`) while keeping atomic commands and open-ended
reflective discussions direct. Users can specify methods or leave selection to
the agent. Existing consent is not reopened at phase boundaries.

## Guides and composition

The nested guides are `capability-timescale`, `align`, `define-goal`, `plan`, and `evaluate`.
`align` owns alignment of mental models against two distinct truths: the agent's belief about human intent (purpose, ambition, priorities, authority) and both parties' beliefs about reality. `evaluate` owns evidence selection, human trace
review, judge calibration, comparisons, and feedback into both understanding
and the work. It separates discovery samples from measurement samples and
requires evidence beyond confidence or agreement to claim improved understanding.
These capabilities interleave; they are not sequential approval stages. The work
lifecycle is Plan (with an internal Plan <-> Review Plan loop) -> Execute <-> Evaluate
-> Review; Align is an orthogonal human-agent checkpoint, most visible on the
converged Plan before Execute for consequential work. Stage heuristics (meta-question,
bidirectional scope and tempo, collapse before optimizing, existing primitives,
coupled measures, cheap probes, interruption closure) are cues, not a checklist.

Tracer bullets are a general Workflow principle: start with a small real path
through outcome and feedback when a critical assumption or integration is
untested, and during alignment run longer read-only checks as silent background
probes that surface only when they change a belief or settle a disagreement.
Engineering and research retain their domain methods and reference Workflow for
shared alignment and evaluation. Simple tasks use direct checks.

`capability-timescale` is a first-class working dimension. It owns current
AI/tool capability evidence and its implications for feasibility, scope,
approach, delegation, resources, and pace. It challenges stale ceilings and
unsupported speed claims, accounts for verification and human attention, and
feeds decisions in Align, Define Goal, Plan, and Evaluate. Reuse current evidence;
investigate again when a consequential assumption or bottleneck changes.

`define-goal` makes outcomes and stopping conditions explicit — rejecting pure
activity phrasing, pairing quantitative targets with non-regression guardrails,
partitioning epistemic support when missing inputs rule out exact verification,
anchoring qualitative judgments and learning outcomes, and keeping constraints
intact across persistence or handoff. Evaluate owns the methods
for checking the evidence. `plan` makes dependencies and checkpoints explicit
when useful, including small serial work; estimates need a requested or explicit
scheduling decision and an evidential basis, not a mandatory template field.

The entry
limits investigation to facts that change the next step; initial discussion does
not require a machine, memory, network, or SDK inventory. Deeper principles live
in `references/working-principles.md`, read for substantial implementation or
recurring bottlenecks. Discussion-only scope excludes prototype implementation.
Goal supervision and Dynamic Workflow provide continuation through background
scripts and executable Python orchestration. Goal
definition does not activate supervision, and dynamic orchestration does not
require goal mode or an alignment document.

Worker, reviewer, supervisor, and orchestrator are roles of persistent peers.
Context and access are chosen for each role. Budget and authority boundaries
apply to every combination. Agent persistence alone does not make scripts or
watchers recoverable.

Workflow describes responsibilities, coordination, and evidence in natural
language. Usage reminders leave agents responsible for preserving
results, handing off, or revising remaining work.

## Owners

- [Workflow](SKILL.md) owns strategy and capability selection.
- [Align](align/SKILL.md) owns alignment of intent and of reality, including calibration.
- [Capability–Timescale](capability-timescale/SKILL.md) owns capability evidence and implications for feasible commitments and pace.
- [Define Goal](define-goal/SKILL.md) owns outcomes and stopping conditions.
- [Plan](plan/SKILL.md) owns explicit dependencies, coordination, and checkpoints.
- [Evaluate](evaluate/SKILL.md) owns general evaluation methods.
- [Working principles](references/working-principles.md) owns tracer bullets.
- [Agent interop](../../../../meiva/agents/docs/agents.md) owns peer lifecycle and communication.
- [Goal supervision](../../coordination/meiva-goal/README.md) owns sustained completion supervision.
- [Dynamic Workflow](../../coordination/meiva-dynamic-workflow/README.md) owns script orchestration guidance.
