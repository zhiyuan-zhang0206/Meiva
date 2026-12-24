# Harness CLIs mount the shared Chrome

## Context

The Host runs one signed-in Chrome for all its Agents. Only Antigravity got it as direct MCP tools.
Claude Code and Codex could reach it through the SDK from a shell, which they almost never did, and
their opening text did not mention it; each CLI reached for a browser of its own instead.

## Decision

- All three CLIs mount the `chrome` tools from one list, each in its own launch format. The current
  behavior is described in [the Chrome document](../../../../meiva_builtins/mcps/docs/chrome/chrome.md#one-shared-chrome).
- The daemon refuses what would disturb the user or leave the signed-in profile, and hides it from
  the catalog.
- A tool is mounted and mentioned only where it can be used: the node's `host.json` configures the
  service and `harness_skip_permissions` is true. Otherwise no CLI would get a call approved, and
  Meiva does not approve browser actions on its own under restricted permissions.
- **Codex differs.** Its built-in computer use stays on for desktop apps, so it does not mount
  Meiva's `computer-use`; its opening text also says not to use its built-in browser. Meiva passes no
  flag that turns a Codex feature off. Its server is named `meiva_chrome`: Codex
  merges a same-named server from the user's config into ours, which can stop the session.

## Alternatives rejected

- **Only the SDK.** The tools are not in the model's tool list, so a CLI uses its own browser.
- **Claude `--strict-mcp-config`.** It would also remove the user's own connectors.
- **Turning off Codex's browser and computer use with flags.** It would take away computer use for
  desktop apps, which works.
