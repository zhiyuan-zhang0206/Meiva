# meiva:link base/deploy/schema/docs/migrations.md

import re
from dataclasses import dataclass
from typing import LiteralString

from base.deploy.schema.migration_errors import MigrationLayoutError
from base.deploy.schema.migration_history import RESET_ANCHOR, RESET_INVENTORY
from base.deploy.schema.migration_layout import STEM_RE


@dataclass(frozen=True)
class ConcurrentIndex:
    schema: str
    name: str
    definition: str
    lock_timeout_ms: int


@dataclass(frozen=True)
class ForwardMigration:
    name: str
    dependencies: frozenset[str]
    sql_sha256: str
    compatible_release: str | None
    verify: LiteralString
    index: ConcurrentIndex | None = None


FORWARD_MIGRATIONS: tuple[ForwardMigration, ...] = ()


def forward_by_name(manifest: tuple[ForwardMigration, ...]) -> dict[str, ForwardMigration]:
    markers: dict[str, ForwardMigration] = {}
    for entry in manifest:
        if not re.fullmatch(STEM_RE, entry.name) or entry.name in markers:
            raise MigrationLayoutError(f"Invalid or duplicate forward marker: {entry.name}")
        if not re.fullmatch(r"[0-9a-f]{64}", entry.sql_sha256):
            raise MigrationLayoutError(f"Invalid SQL digest for {entry.name}")
        if entry.compatible_release is not None and not re.fullmatch(
            r"[0-9a-f]{40}", entry.compatible_release
        ):
            raise MigrationLayoutError(f"Invalid compatible release for {entry.name}")
        if entry.name in RESET_INVENTORY or entry.name == RESET_ANCHOR:
            raise MigrationLayoutError(f"Reset history cannot contain forward marker {entry.name}")
        if entry.name in entry.dependencies:
            raise MigrationLayoutError(f"Forward marker {entry.name} cannot depend on itself")
        if entry.index is not None and entry.index.lock_timeout_ms <= 0:
            raise MigrationLayoutError(f"Index lock timeout must be positive for {entry.name}")
        markers[entry.name] = entry
    return markers
