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
- **Codex differs.** Its built-in computer use stays on for desktop apps, so it does not mount
  Meiva's `computer-use`; its opening text also says not to use its built-in browser. Meiva passes no
  flag that turns a Codex feature off.

## Alternatives rejected

- **Only the SDK.** The tools are not in the model's tool list, so a CLI uses its own browser.
- **Claude `--strict-mcp-config`.** It would also remove the user's own connectors.
- **Turning off Codex's browser and computer use with flags.** It would take away computer use for
  desktop apps, which works.
