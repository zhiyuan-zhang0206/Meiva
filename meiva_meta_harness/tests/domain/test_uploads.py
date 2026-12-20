"""meiva_meta_harness.domain.upload_delivery.paths — url <-> path mapping + traversal-safe resolution.

Pure unit (no DB / no gateway). The traversal guard is security-critical: a
crafted image reference must never resolve outside the agent's upload dir.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from base.agents.messages.inbound_images import image_mime_for, parse_upload_url
from meiva_meta_harness.domain.upload_delivery import paths


class TestParseUploadUrl:
    def test_valid(self) -> None:
        assert parse_upload_url("/api/agents/7/uploads/foo.png") == (7, "foo.png")

    def test_rejects_foreign_url(self) -> None:
        assert parse_upload_url("http://evil.example/x.png") is None
        assert parse_upload_url("/api/agents/7/timeline") is None
        assert parse_upload_url("/api/agents/abc/uploads/x.png") is None

    def test_keeps_nested_name_for_resolver_to_reject(self) -> None:
        # parse does not itself sanitize; it hands the raw name to the resolver.
        assert parse_upload_url("/api/agents/7/uploads/../secret") == (7, "../secret")


class TestUploadDirectories:
    # meiva:note
    # A staging directory left group-readable is repaired before files are read or written.
    def test_staging_dir_is_owner_only(self, tmp_path: Path) -> None:
        staging = tmp_path / "uploads"
        directory = staging / "7"
        directory.mkdir(parents=True)
        directory.chmod(0o755)

        assert paths.agent_upload_dir(7, root=staging) == directory
        assert directory.stat().st_mode & 0o777 == 0o700

    def test_staging_dir_is_per_agent_below_the_root(self, tmp_path: Path) -> None:
        assert paths.agent_upload_dir(7, root=tmp_path, create=False) == tmp_path / "7"

    def test_delivered_copy_lands_in_the_agent_workspace(self, tmp_path: Path) -> None:
        assert paths.delivered_upload_dir(7, home=tmp_path, name="uploads") == (
            tmp_path / "workspaces" / "7" / "uploads"
        )

    def test_delivered_copy_honours_the_configured_name(self, tmp_path: Path) -> None:
        assert paths.delivered_upload_dir(7, home=tmp_path, name="inbox") == (
            tmp_path / "workspaces" / "7" / "inbox"
        )

    def test_delivered_copy_is_created_owner_only(self, tmp_path: Path) -> None:
        directory = paths.delivered_upload_dir(7, home=tmp_path, name="uploads")
        assert directory.is_dir()
        assert directory.stat().st_mode & 0o777 == 0o700


class TestResolveUploadPath:
    def test_resolves_inside_dir(self, tmp_path: Path) -> None:
        p = paths.resolve_upload_path(tmp_path, "foo.png")
        assert p == (tmp_path / "foo.png").resolve()

    def test_rejects_parent_traversal(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="escapes"):
            paths.resolve_upload_path(tmp_path, "../../etc/passwd")

    def test_rejects_absolute(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="escapes"):
            paths.resolve_upload_path(tmp_path, "/etc/passwd")


class TestImageMime:
    def test_known_image_suffixes(self) -> None:
        assert image_mime_for("a.png") == "image/png"
        assert image_mime_for("a.JPG") == "image/jpeg"
        assert image_mime_for("a.webp") == "image/webp"

    def test_non_image_returns_none(self) -> None:
        assert image_mime_for("a.pdf") is None
        assert image_mime_for("a.txt") is None
        assert image_mime_for("noext") is None


def test_upload_url_roundtrips() -> None:
    assert parse_upload_url(paths.upload_url(3, "a.png")) == (3, "a.png")
