---
name: mcp
description: "Manages Meiva MCP connections and wrappers. Use when adding, configuring, inspecting, removing, or troubleshooting an MCP server."
---

# MCP — External Tool Integration

External tool servers (a browser, a language server, a vendor API) are wired in
as **MCP servers**. Once a server is configured on a machine, you call its tools
from code as `meiva.mcps.<server>.<tool>(**args)` — `help(meiva.mcps)` lists the
configured servers, `help(meiva.mcps.<server>)` lists a server's tools.

Configuration is **machine-level**: each box has its own server set (the merged
view of the built-in definitions, the machine config and any built-in feature's `.mcp.json`).

This skill is the CLI reference. To go from "I want to reach tool X" to a
server that is added and proven to work, read
`meiva.help(meiva.skills.meiva_guide.packages.install)` — it covers the major registries
and providers, approval of a specific process or remote connection, and a real
capability check. Its [source map](../packages/install/references/sources.md)
includes the official registry, hosted services, and community marketplaces.

## Add

Paste a server spec straight from a vendor README:

```bash
meiva mcp add <name> --json '{"command": "npx", "args": ["-y", "some-mcp-server"]}'
```

Or build it from flags instead of JSON:

```bash
meiva mcp add <name> --command npx --arg=-y --arg some-mcp-server --env KEY=VALUE
```

`--arg` takes one value; a value that starts with a dash needs the
`--arg=<value>` spelling (`--arg -y` reads as a new option).

`add` replaces an existing server of the same name. A newly added server
connects the next time you call one of its tools — no restart.

### Remote servers

Meiva also accepts a remote **Streamable HTTP** server object. Copy the endpoint
from the vendor's current documentation, then add it with `--json`:

```bash
meiva mcp add vendor --json '{"url":"https://vendor.example/mcp"}'
```

`url` and `command` are mutually exclusive. A remote entry can use static
`headers` or `"oauth": true`, not both. Follow the vendor's auth instructions
and the supported browser authorization flow; never put credentials into a
config overlay or a source repository. Check the running deployment's support and make
a real read-only tool call to verify access. An SSE-only endpoint is not a
Streamable HTTP endpoint.

## List / Remove / Enable / Disable

```bash
meiva mcp list             # the merged MCP server set on this machine
meiva mcp remove <name>    # remove a machine-config server
meiva mcp enable <name>    # toggle a server on this machine
meiva mcp disable <name>
```

`remove` deletes a server you added via machine config; `disable` keeps it but
stops it loading. A built-in or feature-bundled server is not editable here; `disable` turns it off.

## Computer Use

`meiva.mcps.computer_use` and `meiva.mcps.chrome` run locally by default.
Pass `host` to target another fleet machine. Agents on each machine share
Chrome. Read [what to use it for](../../../../mcps/docs/chrome/chrome.md#one-shared-chrome)
before reaching for any other browser.

```bash
meiva computer list       # desktop and browser readiness, and who holds the screen
meiva computer release    # user override to release all local desktop control
```

Observe any host without reserving it. Desktop writes take control automatically
and renew it for 180 seconds of inactivity. Background actions (`ax_act`, and the window input
below) can run on different app processes at once. A peer controlling an app also
protects its element IDs against `ax_tree` on that process. All other pointer and keyboard input,
clipboard writes, visual clicks, focus, menus and raising windows require the
whole screen. On conflict, coordinate with the named holders or wait for release.

From an MCP client that shows images, `snapshot(inline_image=true)` returns the picture with
the path. Pass the returned `inline_frame` unchanged as `frame` when you click, move or drag at
coordinates read from that picture. In `execute_code` the picture is not shown: open `path` with
`meiva.self.attach`. `include_ax_tree=true` adds the front window's controls to a whole-screen
snapshot; prefer `ax_act` on an `eN` id over a click.

To act in a window without bringing it forward or moving the pointer, name the window:

```python
import json
cu = meiva.mcps.computer_use
window = {"pid": 4242, "window_id": 97}         # from cu.list_windows()
shot = json.loads(cu.snapshot(target=window))   # look at shot["path"] with meiva.self.attach
cu.click(x=620, y=168, frame=shot["frame"])     # presses the control at that point
cu.type_text(text="hello", target=window)
cu.key(key="return", target=window)
cu.snapshot(target=window)                      # check the result
```

This input never falls back to the foreground. An error with `background_refused/<reason>` means that
nothing was pressed or sent: use `ax_act`, or `focus_app` and an ordinary call. After any other error, and
after `unanswered: true`, look at the window before you repeat anything. Typing and keys need a native app
whose focused window is the target; for Chromium, Electron and Catalyst apps use `ax_act`. Menu
shortcuts with `cmd` or `ctrl` do not work this way.

`batch` runs up to 20 actions in one call, without another agent acting in between. Use it for a
sequence you can plan in full:

```python
meiva.mcps.computer_use.batch(
    steps=[
        {"tool": "key", "args": {"key": "l", "modifiers": ["cmd"]}},
        {"tool": "type_text", "args": {"text": "example.com"}},
        {"tool": "key", "args": {"key": "return"}},
        {"wait_ms": 1500},
    ],
    snapshot={},
)
```

Coordinates and `eN` ids come from before the call, so look again before you click in a layout that a
step changed. Nothing waits for the screen: add `wait_ms`. A batch with only background actions must
stay in one app, and leaves the rest of the desktop to others. The batch stops at the first failing
step and undoes nothing. Read `completed_steps` before you repeat anything. In `execute_code` a
failed batch raises `MCPCallError` with that report in its message.

Control one host at a time. Call `meiva.mcps.computer_use.release_control()`
when done locally, or `meiva.mcps.computer_use.release_control(host="peer")`
for the remote host you controlled. Release before switching hosts.

## When to Fix Behavior in a Wrapper Instead

If a first-party MCP server (one Meiva ships with) has a behavior bug, the fix is
a thin wrapper MCP server that passes the upstream through and intercepts only
the broken call — not a special-case in the generic MCP call path. Isolate the
fix so it does not pollute the shared channel.
