# Philosophy

Why Meiva is shaped the way it is. `AGENTS.md` "Core principles" is the operational
list — what to do when writing code. This is the single thread underneath it:
only the *why* lives here, the *how* stays in AGENTS.md.

## The bet

Meiva bets the model keeps getting stronger. So every layer is built asking: **can
this scaffolding be stripped later, once the model no longer needs it?**
(*Removable*: output parsing, retry, middleware, SDK surface, long-term memory.
*Not removable*: persistence, wake, and — once one is built — an execution
sandbox; Meiva has none today (see [`SECURITY.md`](../../SECURITY.md)), but the
bet is that a real isolation boundary stays load-bearing even as the model
gets stronger, unlike scaffolding built to cover for a weaker model.)

## The thread

> **Use the strongest invariant that kills the ambiguity, rather than adding
> machinery to manage it.**

Ambiguity — compatibility judgements, fallback branches, in-between states — has
to be babysat by machinery. An invariant makes it not exist. Meiva picks the latter
every time:

| Axis | Not chosen (manage ambiguity) | Chosen (strong invariant) |
|---|---|---|
| Tooling | multi-tool dispatch + per-tool JSON schema | one `execute_code` |
| DB schema | range compatibility (`<=`) | strict equality, raises both directions |
| Cluster version | cross-version compatibility matrix | (proposed) commit-level pinning |
| Model output | parser fallback / `or {}` / `case _:` | let it crash, feed the error back |
| Module boundary | implicit semantics + transitive integration re-run on internal edits | self-describing signature + local unit tests lock semantics |

## Corollaries

1. **Fail-fast is system-level, not just code-level.** AGENTS.md lists the
   code-level cases (parser fallback, `or {}`, `case _:`, "rare but possible"
   comments). The same rule extends to system state: cross-version runtime, a
   stranded paused posture, a half-applied schema — all ambiguous
   in-between states to eliminate, not tolerate.

2. **A closed system is designed as a closed system.** Every node is self-owned,
   controllable, re-spawnable. So enforce consistency rather than inherit the
   open-API reflex of "tolerate drift / stay backward compatible". Tell apart the
   **boundary you don't control** (genuinely needs compatibility — e.g. model
   output) from the **interior you fully control** (should be strictly consistent
   — e.g. cluster version).

3. **Dissolve the problem before solving it.** Commit-level cluster pinning makes
   "are these two versions compatible?" *disappear* rather than answering it.
   That is the real logic of small-core — not "less code", but "less ambiguity to
   babysit".

4. **A compatibility shim hides the problem** (already in AGENTS.md; here is how
   it ties in). A shim buries the real issue in the prompt / data / interface; an
   invariant that breaks should break. Two sides of the same coin.

5. **Fail-fast when a learner is in the loop; reconcile when there is none.**
   Model mistakes, operator mistakes, our own bugs — fail loudly, so the signal
   reaches something that can fix the cause. World drift (a process died, an ACL
   vanished, a pin drifted) has no learner; crashing converts drift into outage —
   reconcile toward explicit desired state instead. Never self-heal our own
   bugs; every reconciler points at a declared spec dimension, heals loudly, and
   chronic healing escalates — a reconciler that fires constantly is masking a
   bug. (Decision: fail-fast vs reconcile boundary — see git log)

6. **Built-in features are the quarantine zone for model-weakness shims.** Core never
   shims (rule 4); a shim that pays for itself today lives in a built-in feature
   (`meiva_builtins/features/`), removable, maintained at full standard while alive, and measures its own
   obsolescence (activation telemetry per model) — "removable" as a gauge, not
   a vibe. The gauge is `base/agents/context/extensions/activation.py`: every feature hook, wrap,
   and prompt section that fires emits one event carrying the model in force,
   counted per contribution by the `plugin_activation` metric.

7. **Every equivalent entry point is an ambiguity the agent must resolve.** A
   second spelling for the same capability costs the model a choice and the
   prompt a sentence explaining it. Keep one entry per capability; see
   [when a public SDK entry earns its place](python-conventions.md#when-a-public-sdk-entry-earns-its-place).

8. **A signature is the semantic contract; local unit tests lock the implementation.**
   Public names, parameters and types encode their own units and semantics: changing
   milliseconds to seconds changes the signature (`backoff_ms` to `backoff_s`, or a
   distinct type) so every caller breaks at check time instead of silently
   misinterpreting a number. A package's own `<pkg>/**/tests/` lock its behavioral
   contract, while consumers test against the explicit interface. Because a semantic
   change is a signature change, an internal edit inside a `strict` locality boundary
   whose public interface is unchanged is proved locally by its own unit tests
   ([self-describing signatures](python-conventions.md#self-describing-signatures-and-local-contract-tests)).

9. **One owner per fact, one writer.** The host owns its databases and is the only reader and
   writer of `state/host.db` and `state/agents/<uuid>/agent.db`. An external harness CLI owns
   its own truth (its transcript); the host translates and manages the CLI's lifecycle (start,
   idle reclaim, a graceful interrupt on restart, then a System Note on resume). CLI, MCP and
   web are thin transports that converge on the host's capability service: no lookup, routing
   or assembly in a front end, callers pass business identifiers such as the agent id, and
   internal concepts never leak into an argument. `host.json` is a closed static bootstrap and
   running-host data lives in SQLite
   ([where host data lives](data/host-state-placement.md),
   [external CLI owns its truth](../decisions/2026-12-18-external-cli-owns-its-truth.md),
   [thin front ends](../decisions/api/2026-12-18-thin-front-ends-one-capability-service.md)).

10. **A rare feature fails atomically.** Make it succeed or fail as one operation with a
    documented manual fix; no generation counters, fencing or recovery chains
    ([defensive patterns](defensive-patterns.md#complexity-must-name-the-failure-it-prevents)).

In one line: every design choice asks *"can a stronger invariant make this
problem not exist?"* Strong model + strong invariants = the least scaffolding.
