from __future__ import annotations

from datetime import datetime
from re import fullmatch

from pydantic import TypeAdapter

from base.agents.to_user.delivery.sqlite_store import (
    MAX_PUBLICATION_ID,
    StoredPublication,
    normalized_publication,
)
from base.api_contracts.user_delivery import UserDeliveryMode
from scripts.data_plane_ops.authority_conversion.plan import PublicationForm
from scripts.data_plane_ops.authority_conversion.references import Rejection
from scripts.data_plane_ops.authority_conversion.source import CutError, FrozenCut, Row

_SUGGESTIONS = TypeAdapter(list[str])


def _reference(row: Row) -> bytes | None:
    source = row.nullable_text("runtime_source_key")
    if source is None:
        return None
    if fullmatch(r"\\x[0-9a-f]{64}", source) is None:
        raise CutError("reference is not a PostgreSQL bytea digest")
    return bytes.fromhex(source[2:])


def _decode_publication(row: Row) -> StoredPublication:
    mode = UserDeliveryMode(row.text("mode"))
    return normalized_publication(
        StoredPublication(
            id=row.integer("id", minimum=1),
            source_key=row.text("source_key"),
            mode=mode.value,
            created_at=datetime.fromisoformat(row.text("created_at")),
            runtime_source_key=_reference(row),
            content=row.nullable_text("content"),
            suggestions=tuple(_SUGGESTIONS.validate_python(row.value("suggestions"), strict=True)),
        )
    )


def _form(publication: StoredPublication) -> PublicationForm:
    if publication.runtime_source_key is not None:
        return "reference"
    return "inline" if publication.content is not None else "absent"


def prepare_publications(
    cut: FrozenCut,
) -> tuple[dict[str, StoredPublication], dict[str, PublicationForm | Rejection]]:
    publications: dict[str, StoredPublication] = {}
    dispositions: dict[str, PublicationForm | Rejection] = {}
    for row in cut.rows:
        if row.table != "agent_publications":
            continue
        try:
            publication = _decode_publication(row)
        except ValueError:
            dispositions[row.digest] = Rejection("invalid_publication_representation")
            continue
        if publication.id == MAX_PUBLICATION_ID:
            dispositions[row.digest] = Rejection("publication_id_exhausted")
            continue
        publications[row.digest] = publication
        dispositions[row.digest] = _form(publication)
    return publications, dispositions
