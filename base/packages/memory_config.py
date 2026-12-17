"""Memory-owned service configuration, independent of agent prompt injection.

`MemoryConfig` is the schema of the one persisted config image of the memory feature,
`<home>/configs/meiva_memory/config.json`. `meiva memory init` reads it directly through
`read_memory_config`; the file is operator-edited JSON and no process writes it.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

MEMORY_CONFIG_NAME = "meiva_memory"


class MemoryConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    lfs_enabled: bool = Field(
        default=False,
        strict=True,
        title="Enable Git LFS for Vault",
        description="Configure Vault LFS tracking during explicit memory initialization.",
        json_schema_extra={"scope": "host", "writable": True, "remote_writable": False},
    )
    lfs_url: str = Field(
        default="",
        title="Git LFS server URL",
        description="LFS endpoint written to the Vault when LFS is enabled and this URL is nonempty.",
        json_schema_extra={"scope": "host", "writable": True, "remote_writable": False},
    )

    indexer_enabled: bool = Field(
        title="Enable memory indexing",
        default=True,
        strict=True,
        description="Run the gateway memory indexer, even when memory index injection is disabled.",
        json_schema_extra={
            "scope": "host",
            "writable": True,
            "remote_writable": False,
            "restart_required": "gateway",
        },
    )


# meiva:note
# The image path is the one the plugin config store has always used for this feature, so an
# operator's existing `configs/meiva_memory/config.json` keeps applying. A missing image is the
# default; an unreadable or invalid one raises.
def read_memory_config(*, home: Path) -> MemoryConfig:
    path = home.resolve() / "configs" / MEMORY_CONFIG_NAME / "config.json"
    try:
        content = path.read_text()
    except FileNotFoundError:
        return MemoryConfig()
    return MemoryConfig.model_validate_json(content)
