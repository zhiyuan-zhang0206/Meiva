from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from base.lm.harness.antigravity.reconciliation.queue_evidence import queue_snapshot
from base.lm.harness.antigravity.trajectory import AgyInterfaceError
from base.lm.harness.antigravity.transcript.input_store import verified_received_keys
from base.lm.harness.antigravity.transcript.snapshot import transcript_path
from base.lm.harness.delivery import Reconciliation, ReconciliationUnavailableError, home_in
from base.lm.harness.session.evidence.model import Indeterminate
from base.lm.harness.session.evidence.record import read_record
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES


# meiva:note
# The read half of Antigravity reconciliation. The queue lives under the injected home at
# `.gemini/antigravity-cli/brain/<conversation>/.system_generated/messages/`: one `<uuid>.json` per
# message, `read.json` mapping delivered ids, and `undelivered/` holding messages still waiting.
# SendUserCascadeMessage entries carry a base64 protobuf `stepPayload` with our `clientMessageId`.
# Internal messages.Hub notices instead carry string `content` and a nonempty string `sender` other
# than `user` (system, background task or peer conversation). Skip those only when `stepPayload` is
# absent: they cannot carry our input id. Malformed entries still raise `AgyInterfaceError`.
# The layout was observed on agy 1.5.5 and is unpublished. A missing queue directory answers None.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
def agy_home(home: Path | None, environ: Mapping[str, str] | None) -> Path:
    if home is not None:
        return home
    return Path(home_in(environ or {}))


def queue_dir(home: Path, conversation_id: str) -> Path:
    return (
        home
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / conversation_id
        / ".system_generated"
        / "messages"
    )


def reconcile_inputs(
    home: Path, conversation_id: str, keys: Sequence[str]
) -> dict[str, Reconciliation] | None:
    directory = queue_dir(home, conversation_id)
    if not directory.is_dir():
        return None
    receipts = queue_snapshot(directory, max_bytes=MAX_BLOCK_BYTES)
    answers = dict.fromkeys(keys, Reconciliation.UNKNOWN)
    if isinstance(receipts, Indeterminate):
        return answers
    for key in keys:
        if (receipt := receipts.get(key)) is not None:
            answers[key] = (
                Reconciliation.IN_CONTEXT
                if receipt.delivered
                else Reconciliation.PERSISTED_UNDELIVERED
            )
    return answers


def reconcile_acp_inputs(
    home: Path, conversation_id: str, keys: Sequence[str]
) -> dict[str, Reconciliation] | None:
    try:
        return _reconcile_acp_inputs(home, conversation_id, keys)
    except (OSError, ValueError, AgyInterfaceError) as exc:
        raise ReconciliationUnavailableError(str(exc)) from exc


def _reconcile_acp_inputs(
    home: Path, conversation_id: str, keys: Sequence[str]
) -> dict[str, Reconciliation] | None:
    path = transcript_path(conversation_id, home=home)
    if path is None:
        return reconcile_inputs(home, conversation_id, keys)
    record = read_record(path, max_bytes=MAX_BLOCK_BYTES)
    received = (
        set[str]()
        if isinstance(record, Indeterminate)
        else verified_received_keys((row.fields for row in record.rows), keys)
    )
    confirmed = {key: Reconciliation.IN_CONTEXT for key in keys if key in received}
    missing = [key for key in keys if key not in confirmed]
    if not missing:
        return confirmed
    old = reconcile_inputs(home, conversation_id, missing)
    return {**confirmed, **(old or dict.fromkeys(missing, Reconciliation.UNKNOWN))}
