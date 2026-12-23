# future/ — TODOs & design drafts

> This directory holds unimplemented design drafts, improvement plans, and recon reports.
> Completed items are deleted (OKF is the source of truth for current state).
> A completed item that carried a load-bearing design decision moves to
> [`docs/decisions/`](../docs/decisions) instead of being deleted.

Organized by **direction**:

- **meiva_harness/agent/** — agent runtime and onboarding plans
- **infra/** — infrastructure (config / security / tests / toolchain)
- **roadmap/** — the strategic capability roadmap

Every row below states what is **left**, not what the doc is about — a doc with
nothing left does not belong here.

## Agent plans and prompt documentation

Unimplemented agent work lives in `future/agent/`. The prompt architecture document
lives with the current agent documentation; these rows track its remaining work.

| File | What's left |
|------|------|
| [Meiva / Meiva Code prompt architecture](../meiva_harness/agent/docs/prompt-architecture.md) | Living doc; the core-vs-`meiva_code` responsibility split + the mechanics-vs-behavior axis. Open: malicious-code refusal stance (pending a threat-model call), a minor whitespace nudge. The `meiva_code` memory layer was **rejected**, not deferred |
| [Compaction redesign](agent/compaction-redesign.md) | Forced / command / spontaneous compact mechanics |
| [External agent timeline from the CLI transcript](agent/transcript-timeline-source.md) | **Complete in code across all three external harnesses** (`claude_code`, `codex`, `antigravity`). Kept open: offline / post-cleanup history, in-flight streaming overlay, sub-agent internal steps, and Insights support |
| [Antigravity on ACP with a private injection RPC](agent/antigravity-acp-hybrid.md) | **All of it** — not started, gated on five message-semantics rulings: move the adapter from print mode to `agy acp`, keep the non-public local RPC only for mid-turn injection; verify image injection, per-session processes, resume reconnect |
| [The native loop as its own process](agent/meiva-harness-process.md) | Process slice landed: `meiva_harness` process and `meiva_harness.db`, host driver. Steered-group reconciliation waits for step 9 |
| [Import an existing agent's history](agent/import-existing-agent-history.md) | Onboarding demo script — distil a new user's Claude Code / Codex history into the memory pool. Gated on going public |

## infra/

| File | What's left |
|------|------|
| [SDK context roots](infra/engineering/sdk-bus-context-generator.md) | Make `require_new_id()` import `new_uuid`, and add the AST test that every context root fills the root values |
| [Effect shells and the debt ratchet](infra/engineering/effect-shell-representation.md) | Decide how an effect shell is represented so that splitting I/O out of a decision module neither hides the calls under purity `none` nor leaves them as debt no edit can clear |
| [Prompt injection — boundary map](infra/security/prompt-injection.md) | No content scan exists (deleted 2026-11-12). Left: the whole structural boundary (sandboxed reader, egress allowlist) |
| [Meizel: bounded container topology, purity ratchets, and standalone polyglot architecture](meizel-standalone-rust-and-polyglot-architecture.md) | Python 15 purity/container-budget rules and `meizel/` dogfooding landed. Left: repo-wide `strict` / `strict-to-be` rollout across Meiva packages, `basedpyright` `reportAny`/`reportUnknown*` + `typings/` stubs, TypeScript (`ui/web/src/`) scanner, and standalone `meizel-rs` binary |
| [Security posture](infra/security/security-posture-debt.md) | Tighten the permissions of world-readable files under `~/.meiva` |
| [Computer Use — per-app access tiers](infra/security/computer-use-app-access-tiers.md) | **All of it** — deferred 2026-10-12, not scheduled. There is no per-app layer today (the denied-app gate was removed 2026-08-10); left: view / click / full tiers, who authorizes and where it persists, a helper-side checkpoint reusing the capture-badge window decision, per-agent vs per-machine grants |
| [Dependency injection](infra/security/dependency-injection.md) | **All of it** — target shape and migration order; nothing built. Left: the structure lint and its baseline, the import-time config reads (44), composition roots per process, the field-ownership slices (survey pending), turn context in `MeivaContext`, background duties as services with sequential loops (audit pending). Open: the non-graph ContextVars, the cross-agent contamination audit, the per-service memory and onboarding cost (memory audit pending), plugins outside the repo |
| [Living tech-debt ledger](tech-debt/ledger.md) | Single "what debt is open now" register maintained through debt reconciliation |

## Top level

| File | Role |
|------|------|
| [**Roadmap**](roadmap/README.md) | ★ The live, ordered list of what Meiva builds next. Buckets: **now**, **north star**, gated-on-sandbox, open-source prerequisites, low-priority, deliberate-no list |
| [web-ai — drive frontier-model web apps](web-ai.md) | Driving ChatGPT / Gemini / Claude through a logged-in browser |
