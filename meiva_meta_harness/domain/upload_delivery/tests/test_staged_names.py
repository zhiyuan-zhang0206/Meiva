"""A staged file is kept under the name `clean_filename` gives it; no name is refused."""

import base64
import hashlib
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    AttachmentPart,
    StoredFile,
    copy_to_workspace,
    read_stored,
    stage_attachment,
    stored_file,
)
from meiva_meta_harness.domain.upload_delivery.naming import MAX_NAME_BYTES, clean_filename
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_AGENT = UUID("0190a000-0000-7000-8000-000000000001")
_DATA = b"attached"


@pytest.mark.parametrize(
    "name",
    [
        "Screenshot 2026-12-28 at 3.05.12\u202fPM.png",
        "ideographic\u3000space.txt",
        "line\u2028break.txt",
        "tab\tand\nline.txt",
        "a" * 251 + ".pdf",
    ],
)
def test_a_file_is_staged_and_copied_under_its_clean_name(tmp_path: Path, name: str) -> None:
    workspace = tmp_path.resolve() / "workspace"
    workspace.mkdir()
    part = AttachmentPart(
        agent=_AGENT,
        id=uuid4(),
        mode="stage",
        name=name,
        sha256=hashlib.sha256(_DATA).hexdigest(),
        size=len(_DATA),
        offset=0,
        data=base64.b64encode(_DATA).decode(),
    )
    database = tmp_path / "agent.db"
    AGENT_DB.ensure(database, darwin=False, timeout_s=5.0)
    with AGENT_DB.write(database, darwin=False, timeout_s=5.0) as conn:
        assert stage_attachment(conn, part) == len(_DATA)
        file = stored_file(conn, part.id)

        def read(stored: StoredFile, offset: int) -> bytes:
            return read_stored(conn, stored, offset)

        copy_to_workspace(workspace, [file], read)
    assert file.name == clean_filename(name)
    assert len(file.name.encode()) <= MAX_NAME_BYTES
    assert (workspace / "uploads" / str(part.id) / file.name).read_bytes() == _DATA
