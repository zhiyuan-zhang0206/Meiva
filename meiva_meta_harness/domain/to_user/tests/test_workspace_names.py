"""Files are listed, opened and watched whatever a person or a program named them."""

import asyncio
import errno
import os
import unicodedata
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

import pytest

from base.agents.to_user.models import WorkspaceDirListing, WorkspaceFileResponse
from meiva_meta_harness.domain.to_user.file_watch import watch_files
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy
from meiva_meta_harness.domain.to_user.host_workspace import (
    HostWorkspaceRead,
    read_host_workspace,
)

_AGENT = UUID("0190a000-0000-7000-8000-000000000001")


def _list(workspace: Path, path: str = "") -> WorkspaceDirListing:
    request = HostWorkspaceRead(agent=_AGENT, mode="list", path=path)
    listing = read_host_workspace(workspace, request, policy=LinkedFilePolicy(workspace.parent))
    assert isinstance(listing, WorkspaceDirListing)
    return listing


def _open(workspace: Path, path: str) -> WorkspaceFileResponse:
    request = HostWorkspaceRead(agent=_AGENT, mode="content", path=path)
    file = read_host_workspace(workspace, request, policy=LinkedFilePolicy(workspace.parent))
    assert isinstance(file, WorkspaceFileResponse)
    return file


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "workspace"
    path.mkdir()
    return path


@pytest.mark.parametrize(
    "name",
    [
        # What macOS calls a screenshot: a narrow no-break space stands before PM.
        "Screenshot 2026-12-28 at 3.05.12\u202fPM.txt",
        "ideographic\u3000space.txt",
        "family \U0001f468\u200d\U0001f469\u200d\U0001f467.txt",
    ],
)
def test_a_name_with_uncommon_characters_opens(workspace: Path, name: str) -> None:
    _ = (workspace / name).write_text("text")
    assert _open(workspace, quote(name)).content == "text"


@pytest.mark.parametrize("name", ["a\nb.txt", "a\x1bb.txt", "a\x85b.txt"])
def test_a_name_with_a_control_character_is_refused(workspace: Path, name: str) -> None:
    _ = (workspace / name).write_text("text")
    with pytest.raises(ValueError, match="invalid path"):
        _ = _open(workspace, quote(name))


def test_a_listed_name_that_starts_with_a_tilde_is_not_the_home(workspace: Path) -> None:
    _ = (workspace.parent / "inner.txt").write_text("in the home")
    _ = (workspace / "~$draft.txt").write_text("lock file")
    (workspace / "~").mkdir()
    _ = (workspace / "~" / "inner.txt").write_text("in the workspace")

    directory, lock = _list(workspace).entries
    assert (directory.name, lock.name) == ("~", "~$draft.txt")
    assert _open(workspace, quote(lock.path)).content == "lock file"
    inside = _list(workspace, quote(directory.path))
    assert (inside.path, inside.parent) == (directory.path, "")
    (inner,) = inside.entries
    assert _open(workspace, quote(inner.path)).content == "in the workspace"


def test_the_parent_of_a_directory(workspace: Path) -> None:
    (workspace / ".github" / "workflows").mkdir(parents=True)
    (workspace / "~" / "sub").mkdir(parents=True)
    parents = [_list(workspace, path).parent for path in ("", ".github", ".github/workflows")]
    assert parents == [None, "", ".github"]
    assert _list(workspace, "./~/sub").parent == "./~"


def test_a_name_that_is_not_text_does_not_hide_the_others(workspace: Path) -> None:
    _ = (workspace / "good.txt").write_text("text")
    try:
        # Linux lets a file have such a name, for example from an old archive.
        os.close(os.open(os.fsencode(workspace) + b"/bad\xff.txt", os.O_CREAT | os.O_WRONLY, 0o600))
    except OSError as error:
        if error.errno != errno.EILSEQ:
            raise
        pytest.skip("this filesystem keeps only names that are text")
    listing = _list(workspace)
    assert [entry.name for entry in listing.entries] == ["good.txt"]
    assert "good.txt" in listing.model_dump_json()


@pytest.mark.parametrize(
    ("link", "on_disk"),
    [
        ("readme.md", "README.md"),
        ("caf\u00e9.md", unicodedata.normalize("NFD", "caf\u00e9.md")),
    ],
)
async def test_a_change_is_heard_when_the_link_spells_the_name_differently(
    workspace: Path, link: str, on_disk: str
) -> None:
    heard: asyncio.Queue[int] = asyncio.Queue()
    stop = asyncio.Event()
    async with asyncio.timeout(60), asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(watch_files([workspace / link], heard.put_nowait, stop))
        assert await heard.get() == 0
        _ = (workspace / on_disk).write_text("new")
        assert await heard.get() == 0
        stop.set()
