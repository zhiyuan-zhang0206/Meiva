"""`meiva mcp` subcommands — manage MCP servers.

MCP is a cross-vendor standard: the same `mcpServers` entry shape that Claude
Code and Codex consume is what Meiva's MCP loader merges. Servers come from the
**built-in** definitions shipped in the repo (`<repo>/meiva_builtins/mcps/*/.mcp.json`,
plus the built-in features' `.mcp.json`) and from the **machine** config
(`$MEIVA_HOME/mcp.json`, edited by `add`/`remove`), applied last so a machine entry
overrides a same-named default. `enable`/`disable` toggle any defined server through the
per-machine `mcp_enabled.json` overlay.

- `add <name> --json '<spec>'`    — paste a server object straight from a vendor
                                    README (`{"command": ..., "args": [...]}`).
- `add <name> --command CMD`      — build the same object from flags
      `[--arg A]... [--env K=V]...`   (convenience for simple stdio servers).
- `list` (alias `ls`)             — merged server set (built-in + plugin +
                                    machine), flagging each origin and which are
                                    disabled.
- `remove <name>`                 — drop a machine-config entry (built-in /
                                    plugin servers are not editable here).
- `enable <name>`                 — toggle an already-defined server on for this
                                    machine without removing its definition.
- `disable <name>`                — toggle an already-defined server off for this
                                    machine without removing its definition.

Every verb here points outward — servers Meiva's own agents connect to. The
cluster control plane is exposed to external MCP clients by the gateway `/mcp`
endpoint, not by this CLI.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TypeGuard

from pydantic import JsonValue

from mmhr.cli.boundary.json_text import loads
from mmhr.cli.commands.extensions.plans.mcp_server_spec import (
    build_server_spec,
    server_summary,
)


def _is_json_object(value: JsonValue) -> TypeGuard[dict[str, JsonValue]]:
    return isinstance(value, dict)


def _machine_config_file(*, home: Path) -> Path:
    from base.host.net.mcp.config import machine_config_path

    return machine_config_path(home=home)


def _read_machine_config(path: Path) -> dict[str, JsonValue]:
    """Read `$MEIVA_HOME/mcp.json` as a dict ({} when absent).

    Raises:
        ValueError: the file is present but not a JSON object.
    """
    if not path.is_file():
        return {}
    data = loads(path.read_text(encoding="utf-8"))
    if not _is_json_object(data):
        # ValueError (not TypeError): malformed config file content, surfaced to the user.
        raise ValueError(f"{path} is not a JSON object (got {type(data).__name__})")
    return data


def _write_machine_config(path: Path, data: dict[str, JsonValue]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def cmd_mcp_add(
    name: str,
    json_spec: str | None,
    command: str | None,
    args: list[str],
    env_pairs: list[str],
    *,
    home: Path,
) -> int:
    """`meiva mcp add <name>` — add/replace a server in the machine MCP config."""
    path = _machine_config_file(home=home)
    try:
        spec = build_server_spec(json_spec, command, args, env_pairs)
        config = _read_machine_config(path)
    except (ValueError, json.JSONDecodeError, OSError) as e:
        print(f"[meiva mcp add] {e}", file=sys.stderr)
        return 1

    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        print(f"[meiva mcp add] {path} mcpServers field is not an object.", file=sys.stderr)
        return 1
    replaced = name in servers
    servers[name] = spec
    _write_machine_config(path, config)

    verb = "replaced" if replaced else "added"
    print(f"[meiva mcp add] {verb} MCP server '{name}' in {path}")
    print("  connects on next use; no restart needed.")
    return 0


def cmd_mcp_list(*, home: Path) -> int:
    """`meiva mcp list` — print the merged server set, flagging each server's
    origin (machine / plugin-built-in) and which are disabled."""
    from base.host.net.mcp.config import load_mcp_config, validate_requirements
    from base.host.net.mcp.enabled import McpEnabledConfigError, read_enabled
    from base.host.net.mcp.transport import MCPError

    try:
        merged = load_mcp_config(include_disabled=True, home=home)
        machine = _read_machine_config(_machine_config_file(home=home))
        enabled = read_enabled(home=home)
        for spec in merged.values():
            validate_requirements(spec)
    except (MCPError, McpEnabledConfigError, ValueError, json.JSONDecodeError, OSError) as e:
        print(f"[meiva mcp list] {e}", file=sys.stderr)
        return 1

    if not merged:
        print("[meiva mcp list] (no MCP servers configured)")
        return 0
    machine_servers = machine.get("mcpServers", {})
    machine_names: set[str] = set(machine_servers) if isinstance(machine_servers, dict) else set()
    for name in sorted(merged):
        # Machine config is the top layer, so a name present there is served by it.
        origin = "machine" if name in machine_names else "plugin/built-in (read-only here)"
        disabled = " [disabled]" if not enabled.get(name, True) else ""
        print(f"  {name}  [{origin}]{disabled}")
        print(f"      {server_summary(merged[name])}")
    return 0


def cmd_mcp_enable(name: str, *, home: Path) -> int:
    """`meiva mcp enable <name>` — turn an MCP server on for this machine."""
    return _set_mcp_enabled(name, enabled=True, home=home)


def cmd_mcp_disable(name: str, *, home: Path) -> int:
    """`meiva mcp disable <name>` — turn an MCP server off for this machine."""
    return _set_mcp_enabled(name, enabled=False, home=home)


def _set_mcp_enabled(name: str, *, enabled: bool, home: Path) -> int:
    from base.host.net.mcp.config import load_mcp_config, validate_requirements
    from base.host.net.mcp.enabled import local_config_path, set_mcp_enabled
    from base.host.net.mcp.transport import MCPError

    merged = load_mcp_config(include_disabled=True, home=home)
    if enabled and name in merged:
        try:
            validate_requirements(merged[name])
        except MCPError as exc:
            print(f"[meiva mcp enable] {exc}", file=sys.stderr)
            return 1
    set_mcp_enabled(name, enabled=enabled, home=home)
    verb = "enabled" if enabled else "disabled"
    print(
        f"[meiva mcp {'enable' if enabled else 'disable'}] {verb} MCP server '{name}' "
        f"in {local_config_path(home=home)}"
    )
    print("  takes effect on the next tool request; no restart needed.")
    if name not in merged:
        print(
            f"  (note: no server named '{name}' is currently defined; "
            "the override will apply if one appears)"
        )
    return 0


def cmd_mcp_remove(name: str, *, home: Path) -> int:
    """`meiva mcp remove <name>` — drop a machine-config MCP entry."""
    path = _machine_config_file(home=home)
    try:
        config = _read_machine_config(path)
    except (ValueError, json.JSONDecodeError, OSError) as e:
        print(f"[meiva mcp remove] {e}", file=sys.stderr)
        return 1

    servers = config.get("mcpServers")
    if not isinstance(servers, dict) or name not in servers:
        print(
            f"[meiva mcp remove] '{name}' is not a machine-config server. "
            "Built-in and plugin-bundled servers are not editable here; `meiva mcp disable` turns one off.",
            file=sys.stderr,
        )
        return 1
    del servers[name]
    _write_machine_config(path, config)
    print(f"[meiva mcp remove] removed '{name}' from {path}")
    return 0
