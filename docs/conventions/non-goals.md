# Things deliberately not done

Things explicitly **not done** at the current stage, and their respective trigger conditions. Prevents "just adding it in passing because it's easy"
from blowing up the scope. Adding items is easier than removing them — when you see something getting built, come here
first and ask "what changed that made it worth doing".

- **Framework-layer "patch agent mistakes" features / hooks**: dangerous API blacklist,
  SyntaxError self-rescue, retry budget, permission checks, model fallback,
  model retry budget, etc. — designs where a framework layer babysits the model — trigger: basically
  won't do. Reasons: (a) retry is resolved inside the tool function; (b) dangerous APIs are handled by
  sandbox + tool-internal hardcoding (e.g. SDK hardcoded to draft-only); (c) with a strong model,
  fail-fast lets the agent see the error and fix it itself, which beats framework shimming.
- **Runtime model routing / fallback as an error-recovery shim or opaque cost/load router**
  (today's single-user positioning): no framework-level mechanism swaps an agent's model mid-run to
  paper over a provider error, or picks one via an opaque/random cost-or-load router — trigger: not
  for a single-user deployment; this is scoped to today's positioning, not a permanent architectural
  no (carve-out below). Reasons: (a) a mid-run model swap invalidates the provider's prompt cache
  (DeepSeek's server-side auto cache, Anthropic `cache_control`),
  undoing the exact savings routing would chase; (b) a hidden runtime router that silently picks the
  model for you is the same "framework babysits the model" indirection already rejected in the item
  above for model-fallback / model-retry-budget shims — opaque, hard to audit turn-to-turn, and
  today a single user is present and can just swap config instead; (c) the right decision-maker
  already has the context — `meiva.agents.spawn(config_overlay={"llm_model": ...})` and the
  `meiva-guide/models` skill's selection guidance put the model choice
  in the hands of whoever is deciding the sub-task, once, at spawn, not a framework router with none
  of that context. **This is not a rejection of multi-model support**: the registry
  (`base/api_contracts/harness/model/model_catalog.py`) backs several providers side by side, each with its own per-model tuning
  (`docs/decisions/runtime/config/2026-07-25-per-model-config-registry.md`) — "single model" language elsewhere
  describes today's default *operating* configuration (one user, one provider live per
  deployment), not a registry limit. What is rejected here is a dispatcher choosing FOR the agent
  inside a turn boundary as a mistake-shim or an opaque router. **Carve-out**: at open-source /
  multi-tenant scale, an ordered provider fallback chain becomes a real *availability* mechanism (no
  user present to swap on an outage) — a different problem from today's mistake-shim, already
  scoped out of this non-goal in
  [`future/roadmap/open-source-prerequisites.md`](../../future/roadmap/open-source-prerequisites.md)
  ("Provider fallback chain"). See `docs/decisions/engineering/design/simplification/2026-07-29-no-runtime-model-routing.md`.
- **Cross-agent atomic rollback**: rollback is of little use in practice (code version drifting from message
  history confuses the agent); use cancel + resend instead — trigger:
  a real use case appears that needs "reset multiple agents together to a point in time"
- **In-repo release rollback**: a failed update stops where it is, reports each host's state and
  exits nonzero; returning a host to `previous` is a manual procedure outside the repository
  ([runbook](runbook.md#updating-a-networked-cluster)) — trigger: manual recoveries become frequent
  enough that a tested, scripted path is worth owning
- **Sync `meiva.agents.spawn` API**: only async fire-and-forget is provided — trigger:
  the actual use case "spawn and immediately wait for a single sub-agent's result" pattern repeatedly surfaces and
  explicit wait inbound is too tedious to write
- **Cascade cancel/terminate**: stopping or terminating an agent acts on that agent alone, never on its
  descendants — trigger: orphan accumulation becomes a problem
- **Sandbox**: V1 runs bare on local; future firecracker / gvisor / seccomp — trigger:
  agent starts modifying its own code (V2), or the agent runs untrusted third-party input
- **Per-agent code-execution sandboxing as the general security boundary**:
  `execute_code` runs the agent's generated Python in a child process on the
  host — no seccomp, no gVisor, no per-call sandbox around any single agent's
  turn. Nothing scans the external content an agent
  reads either (see [no content scan](../decisions/data/security/2026-11-12-no-content-scan.md)). Isolation is
  a deployment decision — a dedicated OS user, machine, or VM per cluster — not
  a runtime property Meiva enforces around the code it executes. This is
  deliberate, not debt, for the same reason auth is not (see "Multi-user
  authorization" below): the actor a sandbox would defend against is the same
  actor holding `execute_code`, so a boundary drawn *inside* the process only
  ever constrains a weaker copy of an actor already on the strong side of it.
  Trigger: this does **not** wait on the disposable-container work
  ([`roadmap/docker-sandbox.md`](../../future/roadmap/docker-sandbox.md)) — that
  substrate isolates a whole throwaway *cluster* for eval / self-code-evolution
  workloads, it is not a general per-agent micro-sandbox for ordinary
  `execute_code` calls. Add one only if a use case appears where a single
  cluster must run agents against each other at different trust levels.
- **Terminal UI (TUI)**: the product surface is the Next.js fleet console
  ([`ui/web/docs/web.md`](../../ui/web/docs/web.md)) and the
  desktop and Android app — not a terminal. Meiva is an always-on, multi-agent fleet:
  supervision means seeing which agents exist, their health, the spawn/
  message graph between them across possibly many
  concurrent agents — state that does not compress into a terminal's
  single-pane model without dropping most of what supervision needs. A TUI
  good enough to actually supervise a fleet ends up reinventing a windowing
  system inside a terminal emulator, which is strictly worse than the browser
  that already provides one. Trigger: basically won't do — this only becomes
  worth building if Meiva's primary usage shifts from an always-on fleet back to
  a single foreground CLI session, which is a different product than the one
  this repo builds. (One-shot ops commands such as `meiva agents ls` remain;
  this non-goal is about a persistent TUI, not those.)
- **Self-CODE-evolution**: agent modifies its own *code* — `meiva.*`, the kernel, the
  system-prompt-*building* code — trigger: evaluation harness (SWE-bench + GAIA subset)
  + the disposable-container sandbox land first; without both, no go. The fuse is real
  *for code*: self-generated code needs a blast-radius boundary, and a self-code-merge
  needs an objective scorecard. See [`roadmap/self-code-evolution.md`](../../future/roadmap/self-code-evolution.md).
  (This is the narrowed successor to the earlier blanket "Self-evolution: agent modifies
  `meiva.*` / system prompt / policy files" no — that wording lumped code together with
  *text*, which the next item splits out.)
- **Self-evolution of skill/memory *text* is NOT a non-goal** (active roadmap item,
  [`roadmap/autonomous-learning-loop.md`](../../future/roadmap/autonomous-learning-loop.md)):
  an agent curating its own `~/.meiva/skills/` + memory-pool markdown executes no new code
  and is `git revert`-reversible, so the sandbox/eval fuse above does not apply — the
  safety property is reversibility, not confinement. Listed here so the split from the
  code fence is explicit, not so the loop is rejected.
- **Agent fork**: permanently removed, including the proposed fork point table.
  Users rarely use rollback in practice (see "Cross-agent atomic rollback" above).
- **Agent containerization**: V1 runs bare on host — trigger: deploying to a non-dev machine, or introducing
  a sandbox layer (linked to the "Sandbox" item)
- **Agent cold start from a warm template process (fork-from-warm / zygote)**: each Meiva Harness session starts a new
  `meiva-harness` process, whose cost is mostly importing Python. A resident process that forks per session to skip that
  is **not done** — trigger: a workload where start-up latency adds up in a *caller's* wait. It does not today: `spawn`
  returns once the Host has recorded the agent, and the Host starts sessions independently of each other. The price would
  be fork-shared state, and macOS has no copy-on-write zygote for a running interpreter.
- **Multi-user authorization**: authentication says that a request comes from the user or from one of their Hosts. It is
  not an identity or permission system: one token file per Host serves the CLI, the SDK and peers, and a browser
  exchanges it for an HttpOnly session cookie
  ([reachability and credentials](data/reachability-and-credentials.md)). None of this restrains an agent, which holds
  `execute_code` (= a shell and the full SDK) and can read whatever its OS user can. **Trigger** for distinct identities
  and permissions: users with different authority, or a sandbox that creates a real boundary around agent code.
- **Per-agent permission checks on SDK calls**: an agent's SDK calls go through its Host's socket, and the Host knows
  which agent is calling. That attributes a call and catches mistakes. It is not a defense against the agent: its code
  runs as the same OS user as the Host and can read the Host's token and files. More checks at that door add complexity
  and no protection. Trigger: a sandbox (firecracker / gvisor / container / different UID). The checks and the sandbox
  only work together.
- **Monitor mechanism dashboard / metrics pipeline / anomaly detection**:
  monitoring window decisions use polling loop + threshold rules; do not introduce Prometheus / Grafana / statsd /
  ML anomaly detection. Trigger: system grows large enough that polling via
  reading the agents' log files + `get_status()` alone can't keep up, or cross-machine monitoring is needed; then
  bring in a metrics pipeline. Distributed tracing is out too.

- **Grouping `base/` / `scripts/` files into subpackages by folder shape alone**
  (proposed groupings `cluster_*` / `machine_*` / `feature_*`, or scripts by lint/devops/delete):
  not done on that basis. Trigger: a candidate group develops genuine internal cohesion that a
  package `__init__` could hide behind a narrow surface. Reasons: (a) a "deep module" (Ousterhout) is
  a narrow interface over a thick implementation — that's the interface/impl ratio of one module,
  **orthogonal to directory depth**.
  A flat directory of many files can be many deep leaves. (b) Folder grouping only adds depth if
  the package hides internal files; a candidate group with zero internal cohesion and wide
  independent external surfaces (each module imported directly by different external consumers)
  wraps into a pass-through barrel (a *shallow* module) plus churn across import sites, for zero
  depth gain. (c) `scripts/` files are standalone entrypoints; the `lint_*` prefix already groups
  them. The [directory budget](python-conventions.md#directory-budget-20-direct-entries) now caps
  flat growth, so over-budget directories do get split — but the split follows cohesion, so each
  new package `__init__` is a real door, never a barrel formed by name prefix. What makes such a
  door real is guarded by the
  [locality rules](python-conventions.md#locality-file-privacy-component-entries-and-single-authorities): a private
  reach-in or a bypassed single authority fails whichever directory it crosses, so widening an
  interface has to happen visibly, in the authority's contract.

- **A dedicated endpoint per "AI does X for you" feature**: a route whose only job is to assemble a prompt and spawn an
  agent with it. The frontend can create an agent with a short first message and open its chat, and *how* to do the task
  lives in the skill that the message points at. Trigger: a case that needs something a plain message cannot express.
