"""meiva_meta_harness.domain.upload_delivery.paths — traversal-safe resolution.

Pure unit (no DB / no gateway). The traversal guard is security-critical: a
crafted image reference must never resolve outside the agent's upload dir.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from base.agents.messages.inbound_images import image_mime_for
from meiva_meta_harness.domain.upload_delivery import paths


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
