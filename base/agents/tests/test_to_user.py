import hashlib
import os
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

import pytest

from base.agents.to_user import (
    ToUserFileTooLarge,
    ToUserReadFailure,
    ToUserReadRequest,
    ensure_document,
    read_document,
    read_failure,
    read_resource,
    resolve_file,
    to_user_limits,
)
from base.agents.to_user.document import read_workspace_document
from base.agents.to_user.host_links import LinkedFilePolicy, verify_link_target
from base.agents.to_user.host_workspace import (
    HostWorkspaceRead,
    WorkspaceFileChangedError,
    WorkspaceFileChunk,
    read_host_linked_file,
    read_host_workspace,
)
from base.agents.to_user.models import WorkspaceFileResponse
from base.agents.to_user.resources import resource_path
from base.config.domains.to_user import ToUserSettings

# meiva:note
# The caps the reader takes as a value; the suite reads the same configured numbers the process
# would have handed a composition root.
LIMITS = to_user_limits(ToUserSettings.from_environment({}))


def test_missing_empty_and_legacy_html(tmp_path: Path) -> None:
    assert read_document(tmp_path, limits=LIMITS).content is None
    (tmp_path / "to_user.html").write_text("<p>Previous context</p>")
    assert read_document(tmp_path, limits=LIMITS).legacy_html
    (tmp_path / "to_user.md").write_text("  ")
    assert read_document(tmp_path, limits=LIMITS).content is None
    (tmp_path / "to_user.md").write_text("# Ready")
    assert read_document(tmp_path, limits=LIMITS).content == "# Ready"
    assert not read_document(tmp_path, limits=LIMITS).legacy_html


def test_atomic_replacement_changes_snapshot(tmp_path: Path) -> None:
    target = tmp_path / "to_user.md"
    target.write_text("Working")
    first = read_document(tmp_path, limits=LIMITS)
    replacement = tmp_path / ".next"
    replacement.write_text("Ready")
    replacement.replace(target)
    second = read_document(tmp_path, limits=LIMITS)
    assert second.content == "Ready"
    assert second.version != first.version
    assert second.modified_at is not None


def test_symlinks_devices_invalid_encoding_and_oversize_are_refused(tmp_path: Path) -> None:
    target = tmp_path / "to_user.md"
    secret = tmp_path / "private"
    secret.write_text("not a document")
    target.symlink_to(secret)
    with pytest.raises(OSError):
        read_document(tmp_path, limits=LIMITS)
    target.unlink()
    os.mkfifo(target)
    with pytest.raises(ValueError, match="regular file"):
        read_document(tmp_path, limits=LIMITS)
    target.unlink()
    target.write_bytes(b"\xff")
    with pytest.raises(UnicodeError):
        read_document(tmp_path, limits=LIMITS)
    target.write_bytes(b"x" * (LIMITS.document_bytes + 1))
    with pytest.raises(ValueError, match="byte limit"):
        read_document(tmp_path, limits=LIMITS)


# meiva:note
# The name the panel puts in its address bar, and the one the read resolves: a file inside the
# workspace is named from the workspace root, one outside it absolutely, so the two forms cannot
# collide and the name alone identifies the file.
def test_a_file_is_named_from_the_workspace_or_absolutely(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    assert resource_path(workspace, workspace / "reports" / "plot.png") == "reports/plot.png"
    assert resource_path(workspace, tmp_path / "note.md") == str(tmp_path / "note.md")
    assert resource_path(workspace, Path("/elsewhere/x.md")) == "/elsewhere/x.md"


def test_relative_absolute_file_uri_and_reference_links(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    asset = tmp_path / "a b.png"
    asset.write_bytes(b"image")
    source = "\n".join(
        [
            "![relative](../a%20b.png)",
            f"[absolute](<{asset}>)",
            f"[uri]({asset.as_uri()})",
            "[reference][asset]",
            "[asset]: ../a%20b.png",
            "[external](https://example.com/report.pdf)",
            "[anchor](#section)",
            "`[code](secret)`",
            "```md\n[code](other-secret)\n```",
            '<img src="html-secret">',
        ]
    )
    (workspace / "to_user.md").write_text(source)
    document = read_document(workspace, limits=LIMITS)
    assert len(document.resources) == 4
    for href, resource in document.resources.items():
        if href == "html-secret":
            assert resource.name == "html-secret"
            assert resource.file == "html-secret"
            continue
        assert resource.name == "a b.png"
        assert resource.file == str(asset)
        assert read_resource(workspace, [resource.file], limits=LIMITS) == b"image"
    with pytest.raises(FileNotFoundError):
        read_resource(workspace, ["missing.png"], limits=LIMITS)


def test_nested_markdown_uses_its_own_directory_and_rechecks_chain(tmp_path: Path) -> None:
    report = tmp_path / "report"
    report.mkdir()
    (tmp_path / "to_user.md").write_text("[report](report/index.md)")
    (report / "index.md").write_text("![plot](plot.png)")
    (report / "plot.png").write_bytes(b"plot")
    first = next(iter(read_document(tmp_path, limits=LIMITS).resources.values()))
    assert first.file == "report/index.md"
    child = read_document(tmp_path, limits=LIMITS, files=[first.file])
    second = next(iter(child.resources.values()))
    assert second.file == "report/plot.png"
    assert read_resource(tmp_path, [first.file, second.file], limits=LIMITS) == b"plot"
    (report / "index.md").write_text("Link removed")
    with pytest.raises(FileNotFoundError):
        read_resource(tmp_path, [first.file, second.file], limits=LIMITS)


# meiva:note
# A link shared before the address bar named files carries digests. A chain element matches the
# current document's own references either by readable name or by the digest that named it, so an
# old link still opens the file it always opened.
def test_a_legacy_digest_chain_still_resolves(tmp_path: Path) -> None:
    (tmp_path / "to_user.md").write_text("[report](report.md)")
    (tmp_path / "report.md").write_text("# Report")
    legacy = hashlib.sha256(b"report.md").hexdigest()
    assert read_resource(tmp_path, [legacy], limits=LIMITS) == b"# Report"
    (tmp_path / "to_user.md").write_text("Link removed")
    with pytest.raises(FileNotFoundError):
        read_resource(tmp_path, [legacy], limits=LIMITS)


def test_linked_file_revision_changes_without_document_edit(tmp_path: Path) -> None:
    (tmp_path / "to_user.md").write_text("![plot](plot.png)")
    (tmp_path / "plot.png").write_bytes(b"before")
    before = read_document(tmp_path, limits=LIMITS)
    (tmp_path / "plot.png").write_bytes(b"after")
    after = read_document(tmp_path, limits=LIMITS)
    assert before.version != after.version
    assert before.resources["plot.png"].version != after.resources["plot.png"].version


def test_resource_limits_and_removed_file(tmp_path: Path) -> None:
    (tmp_path / "to_user.md").write_text("[file](data.bin)")
    target = tmp_path / "data.bin"
    with target.open("wb") as stream:
        stream.truncate(LIMITS.resource_bytes + 1)
    resource = next(iter(read_document(tmp_path, limits=LIMITS).resources.values()))
    with pytest.raises(ValueError, match="byte limit"):
        read_resource(tmp_path, [resource.file], limits=LIMITS)
    target.unlink()
    with pytest.raises(FileNotFoundError):
        read_resource(tmp_path, [resource.file], limits=LIMITS)
    with pytest.raises(ValueError):
        ToUserReadRequest(agent_id=1, files=[""])
    # meiva:note
    # A readable name makes an arbitrary path well formed, so the document's own references are
    # the whitelist: a stranger's absolute path reads nothing even though the shape is legal.
    with pytest.raises(FileNotFoundError):
        read_resource(tmp_path, ["/etc/passwd"], limits=LIMITS)
    depth = LIMITS.chain_depth
    with pytest.raises(ValueError, match=f"between one and {depth}"):
        resolve_file(tmp_path, ["missing.md"] * (depth + 1), limits=LIMITS)


def test_home_reference_and_symlink_target(tmp_path: Path) -> None:

    name = os.path.relpath(tmp_path / "file.txt", Path.home())
    (tmp_path / "file.txt").write_text("shared")
    (tmp_path / "alias.txt").symlink_to(tmp_path / "file.txt")
    (tmp_path / "to_user.md").write_text(f"[home](~/{name})\n[alias](alias.txt)")
    document = read_document(tmp_path, limits=LIMITS)
    assert len(document.resources) == 2
    for resource in document.resources.values():
        assert resource.file == "file.txt"
        assert read_resource(tmp_path, [resource.file], limits=LIMITS) == b"shared"


def test_raw_html_images_and_links_are_resources(tmp_path: Path) -> None:
    (tmp_path / "to_user.md").write_text(
        '<img src="chart.png" alt="chart">\n\n'
        'Inline <a href="notes.md">notes</a> link\n\n'
        '<img src="a&amp;b.png">\n'
    )
    (tmp_path / "chart.png").write_bytes(b"png")
    (tmp_path / "notes.md").write_text("# Notes")
    (tmp_path / "a&b.png").write_bytes(b"amp")
    document = read_document(tmp_path, limits=LIMITS)
    assert set(document.resources) == {"chart.png", "notes.md", "a&b.png"}
    assert document.resources["notes.md"].markdown


def test_footnote_links_are_resources_but_raw_html_blocks_are_not(tmp_path: Path) -> None:
    (tmp_path / "to_user.md").write_text(
        "See note[^1]\n\n[^1]: [report](report.pdf)\n\n<div>\n[hidden](private.txt)\n</div>\n"
    )
    (tmp_path / "report.pdf").write_bytes(b"pdf")
    document = read_document(tmp_path, limits=LIMITS)
    assert set(document.resources) == {"report.pdf"}
    resource = document.resources["report.pdf"]
    assert read_resource(tmp_path, [resource.file], limits=LIMITS) == b"pdf"


def test_ensure_document_seeds_only_a_missing_panel(tmp_path: Path) -> None:
    ensure_document(tmp_path)
    panel = tmp_path / "to_user.md"
    assert panel.read_text() == ""
    panel.write_text("# Keep me")
    marker = panel.stat().st_mtime_ns
    ensure_document(tmp_path)
    assert panel.read_text() == "# Keep me"
    assert panel.stat().st_mtime_ns == marker


def test_every_refused_read_lands_in_one_class(tmp_path: Path) -> None:
    (tmp_path / "to_user.md").write_text("[big](big.md)\n\n[broken](broken.md)")
    (tmp_path / "big.md").write_bytes(b"x" * (LIMITS.document_bytes + 1))
    (tmp_path / "broken.md").write_bytes(b"\xff")
    resources = read_document(tmp_path, limits=LIMITS).resources
    with pytest.raises(ToUserFileTooLarge) as too_large:
        read_document(tmp_path, limits=LIMITS, files=[resources["big.md"].file])
    assert read_failure(too_large.value) is ToUserReadFailure.TOO_LARGE
    with pytest.raises(FileNotFoundError) as gone:
        read_document(tmp_path, limits=LIMITS, files=["missing.md"])
    assert read_failure(gone.value) is ToUserReadFailure.GONE
    with pytest.raises(UnicodeError) as unreadable:
        read_document(tmp_path, limits=LIMITS, files=[resources["broken.md"].file])
    assert read_failure(unreadable.value) is ToUserReadFailure.UNREADABLE


@pytest.mark.parametrize(
    "material", ("linked-root", "linked-parent", "hard-link", "fifo", "invalid-utf8", "oversize")
)
def test_fixed_workspace_documents_refuse_unsafe_sources(tmp_path: Path, material: str) -> None:
    real = tmp_path.resolve() / "real"
    real.mkdir()
    workspace = real / "workspace"
    workspace.mkdir()
    document = workspace / "to_user.md"
    if material == "linked-root":
        link = real / "alias"
        link.symlink_to(workspace, target_is_directory=True)
        workspace = link
    elif material == "linked-parent":
        link = tmp_path.resolve() / "alias"
        link.symlink_to(real, target_is_directory=True)
        workspace = link / "workspace"
    elif material == "hard-link":
        outside = real / "elsewhere.md"
        _ = outside.write_text("outside")
        document.hardlink_to(outside)
    elif material == "fifo":
        os.mkfifo(document)
    elif material == "invalid-utf8":
        _ = document.write_bytes(bytes([255]))
    else:
        _ = document.write_text("Too much input")
    with pytest.raises((OSError, ValueError)):
        _ = read_workspace_document(workspace, "to-user", max_bytes=10)


_AGENT = UUID("0190a000-0000-7000-8000-000000000001")


def _linked_policy(home: Path) -> LinkedFilePolicy:
    return LinkedFilePolicy(home, (home / "authority",), False)


def _linked_request(href: str) -> HostWorkspaceRead:
    return HostWorkspaceRead(agent=_AGENT, mode="content", path=href, source_item_id="source")


@pytest.mark.parametrize("folder", [".codex/worktrees", ".codex/visualizations", ".hidden/reports"])
def test_owner_file_link_visits_an_external_development_worktree(
    tmp_path: Path, folder: str
) -> None:
    home = tmp_path.resolve()
    workspace = home / "workspace"
    workspace.mkdir()
    target = home / folder / "a project" / "repo" / "docs" / "\u6d4b\u8bd5 notes.md"
    target.parent.mkdir(parents=True)
    text = "Only the published document."
    _ = target.write_text(text)
    relative = "~/" + target.relative_to(home).as_posix()
    href = "file://localhost" + quote(str(target)) + "#L2-L4"
    markdown = f"[notes]: {href}\n\nSee [notes]."
    selected = verify_link_target(
        _linked_policy(home), workspace, relative, markdown, legacy_alias=None
    )
    assert selected == target
    result = read_host_linked_file(
        workspace, _linked_policy(home), selected, _linked_request(href), alias=None
    )
    assert isinstance(result, WorkspaceFileResponse) and result.content == text
    assert result.root.kind == "home" and result.root.path == str(home)


def test_owner_file_link_normalizes_agent_cwd_and_platform_paths(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    workspace = home / "workspace"
    policy = _linked_policy(home)
    assert (
        verify_link_target(
            policy, workspace, "../report.md#L3", "[report](<../report.md#L3>)", legacy_alias=None
        )
        == home / "report.md"
    )
    assert (
        policy.target(workspace, "/previous/.meiva/workspaces/42/notes.md", legacy_alias=42)
        == workspace / "notes.md"
    )
    mac = LinkedFilePolicy(home, (), True)
    temporary_report = str(Path("/") / "tmp" / "report.md")
    assert mac.target(workspace, temporary_report, legacy_alias=None).parts[-3:] == (
        "private",
        "tmp",
        "report.md",
    )
    assert mac.target(workspace, "file:///Volumes/Shared/report.md", legacy_alias=None).parts[
        -3:
    ] == ("Volumes", "Shared", "report.md")
    for ordinary in (
        "/etc/hosts",
        "/usr/share/doc/report.md",
        "/previous/.meiva/workspaces/43/notes.md",
    ):
        assert policy.target(workspace, ordinary, legacy_alias=42) == Path(ordinary)


@pytest.mark.parametrize(
    "href",
    [
        "file://remote/Users/person/report.md",
        "/dev/urandom",
        "/proc/self/environ",
        "/private/etc/ssh/ssh_host_rsa_key",
        "~/Library/Keychains/login.keychain-db",
        "~/.ssh/id_ed25519",
        "~/.codex/auth.json",
        "~/.codex/sessions/history.jsonl",
        "~/.gemini/antigravity-cli/antigravity-oauth-token",
        "~/.meiva/state/owner.txt",
        "~/authority/public-name.md",
        "other.pem",
        "/previous/.meiva/workspaces/42/../notes.md",
    ],
)
def test_owner_file_link_rejects_protected_or_foreign_paths(tmp_path: Path, href: str) -> None:
    home = tmp_path.resolve()
    with pytest.raises(ValueError):
        _ = verify_link_target(
            _linked_policy(home), home / "workspace", href, f"[ready]({href})", legacy_alias=42
        )


@pytest.mark.parametrize(
    "markdown",
    [
        "[different](other.md)",
        "`[hidden](report.md)`",
        "```text\n[hidden](report.md)\n```",
    ],
)
def test_owner_file_link_requires_a_rendered_markdown_link(tmp_path: Path, markdown: str) -> None:
    home = tmp_path.resolve()
    with pytest.raises(ValueError, match="does not publish"):
        _ = verify_link_target(
            _linked_policy(home), home / "workspace", "report.md", markdown, legacy_alias=None
        )


def test_owner_linked_file_rechecks_the_exact_regular_file(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    workspace = home / "workspace"
    workspace.mkdir()
    target = home / "published.txt"
    _ = target.write_bytes(b"first")
    policy = _linked_policy(home)
    request = _linked_request(str(target)).model_copy(update={"mode": "raw"})
    chunk = read_host_linked_file(workspace, policy, target, request, alias=None)
    assert isinstance(chunk, WorkspaceFileChunk) and chunk.content_base64 == "Zmlyc3Q="
    replaced = home / "replacement.txt"
    _ = replaced.write_bytes(b"second")
    _ = replaced.replace(target)
    with pytest.raises(WorkspaceFileChangedError):
        _ = read_host_linked_file(
            workspace,
            policy,
            target,
            request.model_copy(update={"version": chunk.version}),
            alias=None,
        )
    alias = home / "alias.txt"
    alias.symlink_to(target)
    linked = read_host_linked_file(workspace, policy, alias, request, alias=None)
    assert isinstance(linked, WorkspaceFileChunk) and linked.name == alias.name
    os.link(target, alias.with_suffix(".hardlink"))
    with pytest.raises(ValueError, match="single-link"):
        _ = read_host_linked_file(workspace, policy, target, request, alias=None)


def test_owner_linked_file_refuses_a_protected_symlink_target(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    target = home / "authority" / "document.md"
    target.parent.mkdir()
    _ = target.write_text("protected fixture")
    alias = home / "published.md"
    alias.symlink_to(target)
    workspace, policy = home / "workspace", _linked_policy(home)
    selected = verify_link_target(
        policy, workspace, alias.as_uri(), f"[Published]({alias.as_uri()})", legacy_alias=None
    )
    with pytest.raises(ValueError, match="unavailable"):
        _ = read_host_linked_file(
            workspace, policy, selected, _linked_request(str(alias)), alias=None
        )


def test_owner_linked_preview_refuses_a_named_pipe(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    target = home / "published.md"
    os.mkfifo(target)
    with pytest.raises(ValueError, match="regular files"):
        _ = read_host_linked_file(
            home / "workspace",
            _linked_policy(home),
            target,
            _linked_request(str(target)),
            alias=None,
        )


@pytest.mark.parametrize("folder", [".github/workflows", ".worktrees/check"])
def test_owner_workspace_normalizes_markdown_targets(tmp_path: Path, folder: str) -> None:
    workspace = tmp_path.resolve()
    target = workspace / folder / "review \u5de5\u4f5c.md"
    target.parent.mkdir(parents=True)
    _ = target.write_text("review")
    relative = quote(target.relative_to(workspace).as_posix())
    for href in (
        f"./scratch/../{relative}#section",
        f"file://localhost{quote(str(target))}#L10-20",
    ):
        file = read_host_workspace(
            workspace, HostWorkspaceRead(agent=_AGENT, mode="content", path=href)
        )
        assert isinstance(file, WorkspaceFileResponse)
        assert file.content == "review"


def test_owner_workspace_preview_follows_a_symlink_only_within_the_workspace(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    workspace = home / "workspace"
    workspace.mkdir()
    source, outside = workspace / "actual.txt", home / "outside.md"
    _ = source.write_text("inside")
    _ = outside.write_text("outside")
    alias = workspace / "alias.md"
    policy = _linked_policy(home)
    request = HostWorkspaceRead(agent=_AGENT, mode="content", path=alias.name)

    alias.symlink_to(source)
    preview = read_host_workspace(workspace, request, policy=policy)
    assert isinstance(preview, WorkspaceFileResponse)
    assert (preview.content, preview.name, preview.path) == ("inside", alias.name, alias.name)

    alias.unlink()
    alias.symlink_to(outside)
    with pytest.raises(ValueError):
        _ = read_host_workspace(workspace, request, policy=policy)


@pytest.mark.parametrize(
    "path",
    [
        "../note.md",
        ".git/config",
        ".env.local",
        "work/node.json",
        "work/credentials.json",
        "client.pem",
    ],
)
def test_owner_workspace_rejects_protected_targets(tmp_path: Path, path: str) -> None:
    with pytest.raises(ValueError):
        _ = read_host_workspace(
            tmp_path.resolve(), HostWorkspaceRead(agent=_AGENT, mode="content", path=path)
        )
