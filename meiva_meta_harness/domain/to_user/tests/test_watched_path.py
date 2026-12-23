"""Only a file the page could read is watched."""

from pathlib import Path

from meiva.support.to_user.document import workspace_document_path
from meiva_meta_harness.domain.to_user.host_workspace import HostFileTarget, watched_path


def test_a_file_the_page_could_not_read_is_not_watched(tmp_path: Path) -> None:
    workspace = tmp_path.resolve()
    secret = workspace / "secret.txt"
    _ = secret.write_text("secret")
    secret.chmod(0)
    (workspace / "to_user.md").symlink_to(secret)

    assert watched_path(workspace, HostFileTarget(path="secret.txt")) is None
    assert workspace_document_path(workspace, "to-user", max_bytes=1024) is None
    # One that is not there yet is, so its arrival is heard.
    assert watched_path(workspace, HostFileTarget(path="later.txt")) == workspace / "later.txt"
