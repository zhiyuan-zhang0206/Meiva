# meiva:note
# `plugins.meiva_code` integration tests — meiva.cwd namespace, files.read wraps,
# AGENTS.md injection dedup, end to end: the surface installed from `plugin.contribute()`, state declared
# through `agent_runtime.contribute()`.

import io
import subprocess
from collections.abc import Iterator
from contextlib import redirect_stdout
from pathlib import Path

import pytest

import meiva
from base.host.env.tests.configuration import SettingValues
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.lifecycle import install
from meiva.support.context.extensions import ExtensionRegistry
from meiva.support.context.tests.agents import fixture_workspace
from meiva.tests.fixtures.exec_slot import unbind_exec_turn
from meiva.tests.fixtures.pin_agent import pin_agent
from meiva.tests.fixtures.scripted_chat_model import Script, ScriptedModels, scripted
from meiva_harness.agent.state import BaseAgentState, CompactState, build_agent_state
from meiva_harness.features.code.tests.surface_support import (
    authority_with,
    catalog_answering,
    install_code_surface,
    is_object_set,
)
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.sdk.understand import wiring as understand_wiring


@pytest.fixture(autouse=True)
def load_meiva_code_plugin(
    model_catalog: ModelCatalog, setting_values: SettingValues
) -> Iterator[None]:
    """Install meiva_code's declared SDK surface (cwd namespace, wraps, skill source) for each
    test and uninstall it after."""
    install_code_surface(model_catalog, authority_with(setting_values, message_timestamps=False))

    yield

    install.uninstall()


# meiva:note
# The surface reinstalled over a catalog whose binding answers `meiva.understand`'s text model
# with a scripted model; the script keeps the requests the wrapped core sent to it.
@pytest.fixture
def understand_script(
    model_catalog: ModelCatalog, setting_values: SettingValues, scripted_models: ScriptedModels
) -> Script:
    model = understand_wiring.MODELS.text
    catalog = catalog_answering(model_catalog, model, lambda ctx: scripted(ctx.model))
    install.uninstall()
    install_code_surface(catalog, setting_values)
    return scripted_models.script(model, "ok")


def make_state_with_cwd(
    cwd: str,
    *,
    injected: set[str] | None = None,
    last_seen_compact: int = 0,
    compact_version: int = 0,
) -> BaseAgentState:
    """Build dynamic AgentState instance filling cwd + optional dedup state + optional compact counter."""
    from meiva_harness.features.code import agent_runtime

    state_cls = build_agent_state(ExtensionRegistry((("meiva_code", agent_runtime.contribute()),)))
    fields: dict[str, object] = {
        "messages": [],
        "halted": False,
        "cwd": cwd,
        "meiva_code__last_seen_compact": last_seen_compact,
    }
    if injected is not None:
        fields["meiva_code__injected_paths"] = injected
    if compact_version:
        fields["compact"] = CompactState(version=compact_version)
    return state_cls.model_validate(fields)


def get_injected_context_notes(state_update: dict[str, object]) -> list[dict[str, str]]:
    """Extract CONTEXT system notes from the exec's messages delta.

    The plugin delivers AGENTS.md / CLAUDE.md notes in-memory through the
    base `messages` channel of `meiva.state_update` (no side-channel file). Each note's content is
    "Project <fname> from <path>:\n\n<body>"."""
    from typing import cast

    from langchain_core.messages import AnyMessage

    from base.api_contracts.harness.values import NoteTag
    from meiva_harness.agent.messages import read_meiva_kwargs
    from meiva_harness.messages.kwargs import MeivaMsgType

    notes: list[dict[str, str]] = []
    for msg in cast(list[AnyMessage], state_update.get("messages", [])):
        kw = read_meiva_kwargs(msg)
        if (
            kw.get("meiva_msg_type") == MeivaMsgType.SYSTEM_NOTE.value
            and kw.get("meiva_note_tag") == NoteTag.CONTEXT.value
        ):
            # meiva:note
            # harness_note_message wraps the content in the `<harness-notice>` envelope.
            # meiva:link meiva_harness/agent/messages/docs/message-format.md
            content = msg.content
            assert isinstance(content, str)
            assert content.startswith("<harness-notice>\n") and content.endswith(
                "\n</harness-notice>"
            )
            head, _, body = content[
                len("<harness-notice>\n") : -len("\n</harness-notice>")
            ].partition("\n\n")
            notes.append({"prefix": head, "content": body})
    return notes


# ── meiva.cwd.get / set ─────────────────────────────────────────────────────


def test_get_cwd_after_set_cwd_reads_new_value_without_changing_process_cwd(tmp_path: Path):
    """Within one turn the logical state changes immediately, while the
    Python process cwd remains an infrastructure property."""
    p1 = tmp_path / "a"
    p2 = tmp_path / "b"
    p1.mkdir()
    p2.mkdir()

    process_context.set_state(make_state_with_cwd(str(p1)))
    process_context.set_state_update({})
    process_cwd = Path.cwd()
    try:
        meiva.cwd.set(p2)
        assert meiva.cwd.get() == p2.resolve()
        assert Path.cwd() == process_cwd
    finally:
        unbind_exec_turn()


# meiva:note
# In a bootstrapped process the default cwd is the workspace registered on the agent's identity.
def test_default_cwd_is_workspace_when_bootstrapped(unit_home: Path):
    from meiva.files import default_cwd

    pin_agent(5, owns_loop=True, meiva_home=unit_home)
    assert default_cwd() == str(fixture_workspace(5, unit_home))


def test_set_cwd_nonexistent_raises(tmp_path: Path):
    """path does not exist → FileNotFoundError, state_update unchanged."""
    fake = tmp_path / "no-such-dir"
    process_context.set_state(make_state_with_cwd(str(tmp_path)))
    process_context.set_state_update({})
    try:
        with pytest.raises(FileNotFoundError):
            meiva.cwd.set(fake)
        assert "cwd" not in meiva.state_update
    finally:
        unbind_exec_turn()


def test_set_cwd_outside_turn_raises(tmp_path: Path):
    """Outside exec turn set_cwd → PluginStateOutsideTurnError."""
    assert not process_context.in_exec_turn()
    with pytest.raises(process_context.PluginStateOutsideTurnError):
        meiva.cwd.set(tmp_path)


# ── files.read wrap: AGENTS.md injection ──────────────────────────────────────


def make_git_repo(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)


def test_read_wrap_injects_agents_md(tmp_path: Path):
    """meiva.files.read("foo.py") walks up cwd path looking for AGENTS.md and
    appends its content as a CONTEXT system note to the exec's messages delta
    (in-memory — no side-channel file)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    make_git_repo(repo)
    (repo / "AGENTS.md").write_text("PROJECT CONVENTIONS")
    target = repo / "foo.py"
    target.write_text("# code")

    process_context.set_state(make_state_with_cwd(str(repo)))
    process_context.set_state_update({})
    try:
        content = meiva.files.read("foo.py")

        assert content == "# code"
        # The note rides the exec's messages delta, not a file / stdout
        notes = get_injected_context_notes(meiva.state_update)
        assert len(notes) == 1
        assert "PROJECT CONVENTIONS" in notes[0]["content"]
        agents_path = str((repo / "AGENTS.md").resolve())
        assert f"Project AGENTS.md from {agents_path}:" == notes[0]["prefix"]
        # injected_paths adds this AGENTS.md
        injected_paths = meiva.state_update["meiva_code__injected_paths"]
        assert is_object_set(injected_paths)
        assert agents_path in injected_paths
    finally:
        unbind_exec_turn()


def test_read_wrap_dedup_via_injected_paths(tmp_path: Path):
    """AGENTS.md already recorded in injected_paths, sibling file read does not re-inject."""
    repo = tmp_path / "repo"
    repo.mkdir()
    make_git_repo(repo)
    agents_md = repo / "AGENTS.md"
    agents_md.write_text("PROJECT")
    (repo / "foo.py").write_text("")

    process_context.set_state(make_state_with_cwd(str(repo), injected={str(agents_md.resolve())}))
    process_context.set_state_update({})
    try:
        buf = io.StringIO()
        with redirect_stdout(buf):
            meiva.files.read("foo.py")

        assert "PROJECT" not in buf.getvalue()
        assert "Project AGENTS.md from" not in buf.getvalue()
        # injected_paths unchanged → doesn't write update
        assert "meiva_code__injected_paths" not in meiva.state_update
    finally:
        unbind_exec_turn()


# ── files.read wrap: line-range params (start/end/limit/with_line_numbers) ──
# The wrapper must forward the paging params to the underlying read at BOTH
# call sites (the outside-a-turn fast-path AND the in-turn cwd-resolved path).
# Plain meiva.files unit tests import the unwrapped function, so they never
# exercise the wrapper — these tests are the coverage that the agent-facing
# meiva.files.read actually accepts the params.


def test_read_wrap_forwards_line_range_fast_path(tmp_path: Path):
    """Outside a turn (not in_exec_turn, fast-path), the wrapper forwards
    start/end/limit/with_line_numbers to the underlying read."""
    p = tmp_path / "f.txt"
    p.write_text("one\ntwo\nthree\nfour\nfive\n")
    assert (
        not process_context.in_exec_turn()
    )  # plugin loaded by autouse fixture, but no active turn
    assert meiva.files.read(str(p), start=2, end=3) == "two\nthree\n"
    assert meiva.files.read(str(p), start=2, limit=2) == "two\nthree\n"
    assert (
        meiva.files.read(str(p), start=3, with_line_numbers=True) == "3: three\n4: four\n5: five\n"
    )
    # Default (path only) is byte-identical to the full file.
    assert meiva.files.read(str(p)) == "one\ntwo\nthree\nfour\nfive\n"


def test_read_wrap_forwards_line_range_in_turn(tmp_path: Path):
    """In-turn (meiva.state set), the wrapper forwards the paging params through
    the cwd-resolved read so agents can page large files / get line numbers."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "f.txt").write_text("one\ntwo\nthree\nfour\nfive\n")
    process_context.set_state(make_state_with_cwd(str(repo)))
    process_context.set_state_update({})
    try:
        assert meiva.files.read("f.txt", start=2, end=3) == "two\nthree\n"
        assert meiva.files.read("f.txt", start=2, limit=2) == "two\nthree\n"
        assert (
            meiva.files.read("f.txt", start=3, with_line_numbers=True)
            == "3: three\n4: four\n5: five\n"
        )
    finally:
        unbind_exec_turn()


def test_read_wrap_target_is_agents_md_marks_but_not_prints(tmp_path: Path):
    """agent directly reads AGENTS.md (primary path) → content returned as value, no longer print marker
    (which would double content in messages); also mark into injected_paths so sibling read
    no longer auto-inject.

    This is meiva_code's "fallback" design semantics: wrap only helps surface when agent hasn't actively read,
    steps aside after active read."""
    repo = tmp_path / "repo"
    repo.mkdir()
    make_git_repo(repo)
    agents_md = repo / "AGENTS.md"
    agents_md.write_text("PROJECT")

    process_context.set_state(make_state_with_cwd(str(repo)))
    process_context.set_state_update({})
    try:
        buf = io.StringIO()
        with redirect_stdout(buf):
            content = meiva.files.read("AGENTS.md")

        assert content == "PROJECT"  # content returned as value
        assert (
            "Project AGENTS.md from" not in buf.getvalue()
        )  # no longer print marker (avoid double surface)
        injected_paths = meiva.state_update["meiva_code__injected_paths"]
        assert is_object_set(injected_paths)
        assert str(agents_md.resolve()) in injected_paths
    finally:
        unbind_exec_turn()


def test_read_wrap_compact_resets_injected_paths(tmp_path: Path):
    """compact.version grows past meiva_code's last_seen_compact →
    wrap entry lazy clears injected_paths, letting AGENTS.md re-surface to agent.

    The monotonic version-counter reset pattern."""
    repo = tmp_path / "repo"
    repo.mkdir()
    make_git_repo(repo)
    agents_md = repo / "AGENTS.md"
    agents_md.write_text("PROJECT")
    (repo / "foo.py").write_text("")

    # previous turn already injected (last_seen_compact=0); but compact has run once → now version=1
    process_context.set_state(
        make_state_with_cwd(
            str(repo),
            injected={str(agents_md.resolve())},
            last_seen_compact=0,
            compact_version=1,
        )
    )
    process_context.set_state_update({})
    try:
        meiva.files.read("foo.py")

        # injected_paths reset → AGENTS.md re-injected into the messages delta
        notes = get_injected_context_notes(meiva.state_update)
        assert len(notes) == 1
        assert "PROJECT" in notes[0]["content"]
        assert meiva.state_update["meiva_code__last_seen_compact"] == 1
    finally:
        unbind_exec_turn()


def test_read_wrap_dedup_within_same_turn(tmp_path: Path):
    """Multiple reads of different sibling files within same turn, same AGENTS.md injected only once.

    state_handle.update synchronously mutates meiva.state working copy, next handle.read()
    immediately sees injected_paths update — no extra turn cache needed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    make_git_repo(repo)
    (repo / "AGENTS.md").write_text("PROJECT")
    (repo / "foo.py").write_text("")
    (repo / "bar.py").write_text("")

    process_context.set_state(make_state_with_cwd(str(repo)))
    process_context.set_state_update({})
    try:
        meiva.files.read("foo.py")
        meiva.files.read("bar.py")

        # same AGENTS.md only injected once
        notes = get_injected_context_notes(meiva.state_update)
        assert len(notes) == 1
        assert "PROJECT" in notes[0]["content"]
    finally:
        unbind_exec_turn()


# ── oversized context file: truncate + archive ─────


def test_read_wrap_oversized_agents_md_truncates_and_archives(
    tmp_path: Path,
    unit_home: Path,
    model_catalog: ModelCatalog,
    setting_values: SettingValues,
):
    """A context file over context_file_max_chars is injected truncated
    (head + tail) with the full text archived to the workspace .exec_output/
    directory — same logic as exec output overflow; the archive path rides in the
    note so the agent can read / grep the complete content."""
    repo = tmp_path / "repo"
    repo.mkdir()
    make_git_repo(repo)
    big = ("HEAD_MARKER" + ("x" * 5000) + "TAIL_MARKER").encode()
    (repo / "AGENTS.md").write_bytes(big)
    (repo / "foo.py").write_text("# code")

    install.uninstall()
    install_code_surface(model_catalog, authority_with(setting_values, context_file_max_chars=500))
    pin_agent(123, meiva_home=unit_home)
    overflow = fixture_workspace(123, unit_home) / ".exec_output"

    process_context.set_state(make_state_with_cwd(str(repo)))
    process_context.set_state_update({})
    try:
        meiva.files.read("foo.py")
        notes = get_injected_context_notes(meiva.state_update)
        assert len(notes) == 1
        assert "HEAD_MARKER" in notes[0]["content"], "head must survive"
        assert "TAIL_MARKER" in notes[0]["content"], "tail must survive"
        assert "output truncated" in notes[0]["content"]
        # full content archived, path reported in the note
        files = list(overflow.glob("exec_*.txt"))
        assert len(files) == 1
        assert str(files[0]) in notes[0]["content"]
        assert files[0].read_bytes() == big
    finally:
        unbind_exec_turn()
