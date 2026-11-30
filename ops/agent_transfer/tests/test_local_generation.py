from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from base import paths
from ops.agent_transfer.archive_io import pack_workspace
from ops.agent_transfer.budget import WorkspaceTransferLimits
from ops.agent_transfer.errors import WorkspaceTransferConflictError, WorkspaceTransferCorruptError
from ops.agent_transfer.local_generation import lock_workspace_generation

_LIMITS = WorkspaceTransferLimits(max_files=20, max_bytes=1024)
_TICKET = "12" * 16
_AGENT_ID = 81


@pytest.fixture
def transfer_bundle(tmp_path: Path) -> tuple[bytes, str]:
    home = tmp_path / "source"
    workspace = paths.workspace_path(home, _AGENT_ID)
    workspace.mkdir(parents=True)
    _ = (workspace / "state").write_text("new", encoding="utf-8")
    _, bundle = pack_workspace(
        home=home,
        agent_id=_AGENT_ID,
        transfer_id=_TICKET,
        source_machine="source",
        killed_shell_sessions=[],
        limits=_LIMITS,
    )
    return bundle, hashlib.sha256(bundle).hexdigest()


def test_abort_removes_only_ticket_staging(
    tmp_path: Path, transfer_bundle: tuple[bytes, str]
) -> None:
    home = tmp_path / "target"
    workspace = paths.workspace_path(home, _AGENT_ID)
    workspace.mkdir(parents=True)
    state = workspace / "state"
    _ = state.write_text("old", encoding="utf-8")
    bundle, digest = transfer_bundle

    with lock_workspace_generation(home=home, agent_id=_AGENT_ID) as local:
        assert local.generation() is None
        assert local.staged_manifest(_TICKET, digest=digest, limits=_LIMITS) is None
        manifest = local.stage(_TICKET, bundle, digest=digest, limits=_LIMITS)
        assert local.staged_manifest(_TICKET, digest=digest, limits=_LIMITS) == manifest
        assert manifest.files_count == 1
        assert state.read_text(encoding="utf-8") == "old"
        assert local.abort(_TICKET)
        assert not local.abort(_TICKET)
        assert local.staged_manifest(_TICKET, digest=digest, limits=_LIMITS) is None
        assert state.read_text(encoding="utf-8") == "old"


def test_promote_recovers_after_renames_and_fences_the_old_generation(
    tmp_path: Path, transfer_bundle: tuple[bytes, str]
) -> None:
    home = tmp_path / "target"
    workspace = paths.workspace_path(home, _AGENT_ID)
    workspace.mkdir(parents=True)
    state = workspace / "state"
    _ = state.write_text("old", encoding="utf-8")
    bundle, digest = transfer_bundle

    with lock_workspace_generation(home=home, agent_id=_AGENT_ID) as local:
        _ = local.stage(_TICKET, bundle, digest=digest, limits=_LIMITS)
        local.begin_promotion(_TICKET, expected_generation=None)
        claim_paths = workspace.parent / f".transfer-{_AGENT_ID}-{_TICKET}"
        backup = claim_paths / "previous"
        _ = workspace.replace(backup)

    with lock_workspace_generation(home=home, agent_id=_AGENT_ID) as local:
        assert local.generation() == _TICKET
        assert not local.is_ready(_TICKET)
        with pytest.raises(WorkspaceTransferConflictError):
            local.begin_promotion("34" * 16, expected_generation=None)
        with pytest.raises(WorkspaceTransferConflictError):
            _ = local.abort(_TICKET)
        with pytest.raises(WorkspaceTransferCorruptError):
            _ = local.promote(_TICKET, digest="0" * 64, limits=_LIMITS)
        _ = local.promote(_TICKET, digest=digest, limits=_LIMITS)

    with lock_workspace_generation(home=home, agent_id=_AGENT_ID) as local:
        _ = local.promote(_TICKET, digest=digest, limits=_LIMITS)
        assert state.read_text(encoding="utf-8") == "new"
        assert (backup / "state").read_text(encoding="utf-8") == "old"
        local.record_harness(_TICKET, "codex")
        local.mark_ready(_TICKET)
        assert local.is_ready(_TICKET, harnesses=["codex"])
        assert not local.is_ready(_TICKET, harnesses=[])
        assert not local.is_ready(_TICKET, harnesses=["codex", "claude_code"])
        assert local.finish_target(_TICKET)
        assert not local.finish_target(_TICKET)
        assert not backup.exists()
        assert state.read_text(encoding="utf-8") == "new"


def test_source_export_is_immutable_until_finalize(
    tmp_path: Path, transfer_bundle: tuple[bytes, str]
) -> None:
    home = tmp_path / "source"
    bundle, _ = transfer_bundle
    with lock_workspace_generation(home=home, agent_id=_AGENT_ID) as local:
        assert local.read_export(_TICKET, limits=_LIMITS) is None
        local.save_export(_TICKET, bundle)
        with pytest.raises(WorkspaceTransferConflictError):
            local.save_export(_TICKET, b"different bundle")

    with lock_workspace_generation(home=home, agent_id=_AGENT_ID) as local:
        assert local.read_export(_TICKET, limits=_LIMITS) == bundle
        assert local.finish_source(_TICKET)
        assert not local.finish_source(_TICKET)
        assert local.read_export(_TICKET, limits=_LIMITS) is None
