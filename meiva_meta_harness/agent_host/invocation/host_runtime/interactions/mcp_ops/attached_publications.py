"""Explicit publications owned by the home of a paired Antigravity session."""

from datetime import datetime
from sqlite3 import Connection

from base.api_contracts.external_bridge.wire import AdmissionReceipt
from meiva_meta_harness.agent_host.invocation.host_local import ClientBinding
from meiva_meta_harness.domain.to_user.delivery.inline import visible_inline_content
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import (
    StoredPublication,
    append_inline_publication,
)


def publish_explicit(
    conn: Connection,
    binding: ClientBinding,
    *,
    operation: str,
    content: str,
    suggestions: tuple[str, ...],
    inbox_id: int | None,
    now: datetime,
    receipt: AdmissionReceipt | None = None,
) -> StoredPublication:
    visible = visible_inline_content(content)
    if visible is None:
        raise ValueError("The publication requires visible content")
    if receipt is not None and receipt.provider != binding.provider:
        raise ValueError("Admission receipt provider does not match the binding")
    if (
        receipt is not None
        and conn.execute(
            "SELECT 1 FROM host_client_admission JOIN host_client_inbox_ack USING (inbox_id) "
            "WHERE inbox_id = ? AND provider = ? AND native_key = ? AND binding_id = ?",
            (inbox_id, receipt.provider, receipt.native_key, binding.binding_id),
        ).fetchone()
        is None
    ):
        raise ValueError("Native opening has not been admitted for this inbox item")
    key = f"client-explicit:{binding.binding_id}:{operation}"
    return append_inline_publication(conn, key, visible, created_at=now, suggestions=suggestions)
