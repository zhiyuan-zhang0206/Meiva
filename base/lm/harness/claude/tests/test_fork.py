from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest
from claude_agent_sdk import project_key_for_directory

from base.lm.harness import FileSessionRegistry
from base.lm.harness.base_session import ForkSourceUnavailableError, SessionAuthority
from base.lm.harness.claude.session import fork_source_available
from base.lm.harness.claude.tests.fake_sdk import FakeSDK, Say
from base.lm.harness.claude.tests.support import Harness, start
from base.lm.harness.delivery.tests.sent import send
from base.lm.harness.events import SessionBound
from base.lm.harness.session.evidence.fork import read_clone_evidence

SOURCE = 7
CHILD = 8
SOURCE_SESSION = "a026512c-c900-408b-b60d-1c67013b2d4f"
FIXTURE = Path(__file__).parents[1] / "transcript/tests/fixtures/fork/main.jsonl"


async def _source(tmp_path: Path, registry: FileSessionRegistry, sdk: FakeSDK) -> Harness:
    path = tmp_path / ".claude" / "projects" / "fixture" / f"{SOURCE_SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    _ = path.write_bytes(FIXTURE.read_bytes())
    source = await start(
        tmp_path, agent_id=SOURCE, registry=registry, session_id=SOURCE_SESSION, sdk=sdk
    )
    await source.wait_for(lambda event: isinstance(event, SessionBound))
    await source.stop()
    return source


async def _child(
    workspace: Path,
    registry: FileSessionRegistry,
    sdk: FakeSDK,
    *,
    home: Path,
    authority: SessionAuthority | None = None,
) -> Harness:
    return await start(
        workspace,
        agent_id=CHILD,
        registry=registry,
        sdk=sdk,
        fork_source_agent_id=SOURCE,
        environ={"HOME": str(home)},
        authority=authority,
    )


@pytest.mark.parametrize("exact_project", [True, False])
async def test_fork_source_probe_reads_claude_project_layouts(
    tmp_path: Path, exact_project: bool
) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    await _source(tmp_path, registry, FakeSDK())
    record = registry.load(SOURCE, harness="claude_code")
    assert record is not None
    claude_home = tmp_path / ".claude"
    transcript = claude_home / "projects" / "fixture" / f"{SOURCE_SESSION}.jsonl"
    if exact_project:
        project = claude_home / "projects" / project_key_for_directory(record.cwd)
        project.mkdir()
        transcript = transcript.rename(project / transcript.name)
    environ = {"CLAUDE_CONFIG_DIR": str(claude_home)}
    assert fork_source_available(environ, record)
    transcript.unlink()
    assert not fork_source_available(environ, record)


async def test_offline_sdk_seals_rewritten_prefix_before_child_input(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    sdk = FakeSDK()
    await _source(tmp_path, registry, sdk)
    child_workspace = tmp_path / "child-workspace"
    child_workspace.mkdir()
    sdk.scripts = [[Say("ok")]]
    child = await _child(child_workspace, registry, sdk, home=tmp_path)
    try:
        opt = sdk.clients[-1].options
        evidence = read_clone_evidence(
            registry.path(CHILD, "claude_code").with_suffix(".clone-legacy")
        )
        assert evidence is not None
        clone = evidence.context.child_session_id
        assert clone != SOURCE_SESSION
        assert opt.resume == clone
        assert opt.cwd == str(child_workspace)
        assert opt.fork_session is False
        assert sdk.clients[-1].queries == []
        bound = await child.wait_for(lambda event: isinstance(event, SessionBound))
        assert bound.session_id == clone and bound.resumed
        assert len(evidence.context.inherited_ids) == 12
        assert all(old != new for old, new in evidence.context.inherited_ids)
        transcript = Path(evidence.effect_floor.source)
        assert transcript.stat().st_size == evidence.effect_floor.end > 0
        floor = json.loads(registry.path(CHILD, "claude_code").with_suffix(".floor").read_bytes())
        assert floor == {"session_id": clone, "floor": evidence.effect_floor.end}
        outcome = await (await send(child, "fork note")).outcome()
        assert outcome.text == "ok"
        assert sdk.clients[-1].queries == ["fork note"]
    finally:
        await child.stop()


async def test_sealed_clone_recovers_before_registry_write_and_preserves_options(
    tmp_path: Path,
) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    sdk = FakeSDK()
    await _source(tmp_path, registry, sdk)
    first = await _child(tmp_path, registry, sdk, home=tmp_path)
    bound = await first.wait_for(lambda event: isinstance(event, SessionBound))
    await first.stop()
    source_options = asdict(sdk.clients[0].options)
    child_options = asdict(sdk.clients[1].options)
    differing = {name for name in source_options if source_options[name] != child_options[name]}
    assert differing <= {"env", "resume"}
    assert registry.delete(CHILD)
    assert registry.delete(SOURCE)
    recovered = await _child(tmp_path, registry, sdk, home=tmp_path)
    try:
        assert sdk.clients[-1].options.resume == bound.session_id
        record = registry.load(CHILD, harness="claude_code")
        assert record is not None and record.session_id == bound.session_id
        assert recovered.session.context_digests == {}
    finally:
        await recovered.stop()


async def test_fork_retries_creation_with_receipted_epoch_after_restart(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    sdk = FakeSDK()
    await _source(tmp_path, registry, sdk)
    attempts: list[tuple[str, int | None]] = []

    async def is_blocked(_session: str) -> bool:
        return False

    async def record_creation(session: str, epoch: int | None) -> None:
        attempts.append((session, epoch))
        if len(attempts) == 1:
            raise ConnectionError("creation write interrupted")

    with pytest.raises(ConnectionError, match="creation write interrupted"):
        await _child(
            tmp_path,
            registry,
            sdk,
            home=tmp_path,
            authority=SessionAuthority(is_blocked, record_creation, epoch=2),
        )
    assert registry.load(CHILD, harness="claude_code") is None
    clone, _ = attempts[0]
    child = await _child(
        tmp_path,
        registry,
        sdk,
        home=tmp_path,
        authority=SessionAuthority(is_blocked, record_creation, epoch=3),
    )
    try:
        assert attempts == [(clone, 2), (clone, 2)]
        assert sdk.clients[-1].options.resume == clone
    finally:
        await child.stop()


async def test_a_fork_whose_source_has_no_session_here_is_refused(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    with pytest.raises(ForkSourceUnavailableError, match="holds no CLI session"):
        await _child(tmp_path, registry, FakeSDK(), home=tmp_path)
