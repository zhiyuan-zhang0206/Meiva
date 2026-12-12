from __future__ import annotations

from sqlite3 import Connection

from base.agents.runtime_events.provider_binding import (
    ensure_binding_schema,
    import_record_binding,
    list_record_binding_ids,
    read_record_binding,
)
from scripts.data_plane_ops.authority_conversion.provider_source import ProviderImport
from scripts.data_plane_ops.authority_conversion.source import CutError


def import_providers(conn: Connection, providers: list[ProviderImport]) -> None:
    ensure_binding_schema(conn)
    for expected in providers:
        binding = expected.binding
        _ = import_record_binding(conn, binding.batch, start_anchor=binding.start_anchor)


def verify_providers(conn: Connection, providers: list[ProviderImport]) -> None:
    expected_ids = tuple(sorted(item.binding.batch.binding_id for item in providers))
    actual_ids = list_record_binding_ids(conn)
    if actual_ids != expected_ids:
        raise CutError("provider binding inventory differs from the source")
    for item in providers:
        key = item.binding.batch.binding_id
        if read_record_binding(conn, key) != item.binding:
            raise CutError(f"provider binding {key} differs from the verified source")
