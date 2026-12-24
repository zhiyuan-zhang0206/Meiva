---
name: modification-layers
description: "Routes Meiva changes to packages, skills, MCP servers, or kernel development. Use when choosing where a customization belongs."
---

# Modification layers

You (and your user) modify an Meiva deployment at four distinct layers. Each has
its own medium, its own apply mechanism, and its own gate-holder. Picking the
wrong layer wastes the heavy machinery of a higher one — or, worse, applies an
unreviewed change through a shortcut that does not exist. The design record is
`docs/decisions/extensions/skills/2026-08-19-four-layer-modification-model.md`.

| Layer | You change | Applies via | Gate-holder |
|---|---|---|---|
| **L1 — add** | Add an existing extension: copy a skill directory into `$MEIVA_HOME/skills/` (after `meiva skill scan`), or `meiva mcp add` a server | Next skill scan / next use — no restart | Deployment owner (supply-chain scan) |
| **L2 — skill edit** | A SKILL.md under `$MEIVA_HOME/skills/` (a built-in skill is changed in the code tree, L4) | Immediately at the next invocation — skill bodies are read fresh (mtime-cached) each time a skill is loaded | The agent / deployment owner |
| **L4 — kernel change** | The Meiva kernel repo itself | PR → CI → human merge → user deploy (agent-host deployer) | Upstream maintainer + CI |

A user cluster update belongs to **L4 only** (plus routine version tracking).
If your change never touches the kernel repo, no PR pipeline and no cluster
rollout is involved.

## Routing

- **L1** — the `meiva-guide.packages.install` skill (verified addition of skills /
  MCP servers).
- **L2** — edit the SKILL.md; your next invocation of the skill reads the new
  body. Two catch-up delays are deliberate: the system-prompt **index**
  (name + description lines) is a snapshot rebuilt only at compact/spawn, and
  **other live agents** are not notified that the catalog changed — their
  prompts also catch up at their next compact/spawn. There is no broadcast
  mechanism yet (planned to ride the cluster registry's skill-sync event). The
  built-in skills in the same folder are the exception: each Host start replaces an
  edited one with the release's copy, so durable edits to them are kernel changes — L4.
- **L3** — retired: there is no external plugin layer. Skills and MCP servers are the
  only extension boundary; built-in features (`meiva_builtins/features/`) are a
  static kernel-shipped base set and change via L4.
- **L4** — file an issue or a PR against the kernel repo. Contributors read
  the `meiva-self-development` skill (the kernel-contributor manual: worktree →
  PR → CI → merge → user update).

## Safety: the production checkout is not a workspace

> `<host_home>/current` (default `~/.meiva/host/current`, a link to
> `<host_home>/releases/<release_id>`) is the tree the live host boots from — it
> is not your working copy. A stray edit there breaks every new agent spawn on
> that host (agents start from on-disk code, not memory), and the next deploy
> replaces the release and discards it. To change kernel code, work in a
> separate clone/worktree like any other contributor.

Equally: there is **no in-process shortcut** at any layer. Editing source that
a running process already imported and calling `importlib.reload(...)` does
not take effect and can corrupt in-flight state. L2 applies at the next skill
invocation, L4 at the rollout — nothing applies by
reloading a live module.

## When something is broken at a lower layer than you can fix

A kernel bug found while working at L1–L2 escalates to L4: open an issue (or a
PR) against the upstream kernel repo. Do not patch the prod checkout, do not
fork the behavior in a skill or MCP server when the kernel contract itself is wrong.
