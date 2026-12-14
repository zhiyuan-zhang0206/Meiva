from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class InventoryItemHostState(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "One plugin/MCP server's state on ONE host, in the cross-machine aggregate.\n"
                "\n"
                "`present` is False when the host doesn't have this plugin/server at all\n"
                '(installed elsewhere but not here) — the cell renders "not installed" and\n'
                "offers no toggle. When present, `enabled` is the effective state and\n"
                "can_enable/reason are the host's read-time capability verdict (None = no gate)."
            )
        }
    )

    present: bool
    enabled: bool
    can_enable: bool | None = None
    reason: str | None = None


class InventoryItemAggregate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "One plugin or MCP server, collapsed across every reachable host.\n"
                "\n"
                '`kind` is "plugin" | "mcp". `hosts` maps each reachable machine name to its\n'
                "per-host state (a machine lacking this item -> present=False)."
            )
        }
    )

    name: str
    kind: str
    description: str
    hosts: dict[str, InventoryItemHostState]


class InventoryAggregate(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "GET /api/inventory response — the cross-machine plugin + MCP matrix.\n"
                "\n"
                "`machines` is every machine name considered (the column set). `unreachable`\n"
                "is the subset whose inventory read timed out / failed (their cells are\n"
                "unknown). `plugins` / `mcp_servers` are the collapsed rows."
            )
        }
    )

    machines: list[str]
    unreachable: list[str]
    plugins: list[InventoryItemAggregate]
    mcp_servers: list[InventoryItemAggregate]


class InventoryItemWriteResult(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "Per-item verdict of a PUT /api/inventory write (`ok` + reason when rejected)."
            )
        }
    )

    ok: bool
    reason: str | None = None


class InventoryWriteResult(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "PUT /api/inventory response — per-item results + atomic `applied` flag."
            )
        }
    )

    applied: bool
    plugin_results: dict[str, InventoryItemWriteResult]
    mcp_results: dict[str, InventoryItemWriteResult]


SkillLayer = Literal["core", "plugin", "machine", "untracked"]


class SkillView(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "One skill in the load dir, correlated with its registry entry.\n"
                "\n"
                '`modified_locally` is the converge "was hand-edited" signal — the on-disk\n'
                "copy's tree hash no longer matches the `content_hash` converge last wrote\n"
                "(always False for machine/untracked entries, which carry no managed hash).\n"
                "`origin_path` is the source tree a converge-managed copy derives from."
            )
        }
    )

    name: str
    layer: SkillLayer
    enabled: bool
    modified_locally: bool
    origin_path: str | None = None


class SkillsView(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": ("Every top-level directory in this host's skills load dir.")
        }
    )

    skills: list[SkillView]


class UiStatContribution(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": (
                "One status-panel card a plugin declares.\n\n"
                "Declaration only: the card's existence and label. Its value is runtime\n"
                "data keyed by `(plugin, id)` in `plugin_stats` (written by the plugin's own\n"
                "refresh code, read through `GET /api/stats/dashboard`), and the panel joins\n"
                "the two halves on `(plugin, id)`. A declared card with no value row is an\n"
                "explicit empty state — a card can exist on a machine whose credentials do\n"
                "not, which is the case this split exists to serve."
            )
        }
    )

    plugin: str
    id: str
    label: str


class UiContributionsResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "description": ("Status-panel cards the cluster's enabled plugins declare.")
        }
    )

    stats: list[UiStatContribution]
