# future/ — work that is not done

Each file here says what is **left**, against the code as it is now. Finished work is deleted: the
documentation beside the code describes it, and a choice worth remembering is in
[`docs/decisions/`](../docs/decisions).

## Strategy

| File | What is left |
|------|------|
| [**Roadmap**](roadmap/README.md) | The ordered list of what Meiva builds next, and what it decided not to build |

## Agent

| File | What is left |
|------|------|
| [Import an existing agent's history](agent/import-existing-agent-history.md) | All of it: distill a new user's Claude Code or Codex history into memory |
| [Narrower default skill list](prompt-default-skill-selection.md) | The trial that would justify hiding specialist skills from general agents |
| [Prompt architecture](../meiva_harness/agent/docs/prompt-architecture.md) | A current document with one open question: a stance on malicious code |

## Security

| File | What is left |
|------|------|
| [Prompt injection](infra/security/prompt-injection.md) | The whole structural boundary: a sandboxed reader and an egress allowlist |
| [Computer Use access tiers](infra/security/computer-use-app-access-tiers.md) | All of it, not scheduled: view, click and full control per application |

## Engineering

| File | What is left |
|------|------|
| [Typing and purity rollout](typing-and-purity-rollout.md) | `reportAny` as an error everywhere, more `strict` packages, a TypeScript scanner |
| [App distribution](ui-app.md) | Apple signing and notarization, closed-app push, a stronger network boundary on Android |
| [Tech-debt ledger](tech-debt/ledger.md) | The one register of open debt |
