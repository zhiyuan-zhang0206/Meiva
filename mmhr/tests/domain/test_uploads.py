"""Image MIME types of inbound attachment names."""

from __future__ import annotations

from base.agents.messages.inbound_images import image_mime_for


class TestImageMime:
    def test_known_image_suffixes(self) -> None:
        assert image_mime_for("a.png") == "image/png"
        assert image_mime_for("a.JPG") == "image/jpeg"
        assert image_mime_for("a.webp") == "image/webp"

    def test_non_image_returns_none(self) -> None:
        assert image_mime_for("a.pdf") is None
        assert image_mime_for("a.txt") is None
        assert image_mime_for("noext") is None
