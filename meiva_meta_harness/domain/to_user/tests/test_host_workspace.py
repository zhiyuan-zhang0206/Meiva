import pytest

from meiva_meta_harness.domain.to_user.host_workspace import passive_content_type


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("voice.m4a", "audio/mp4"),
        ("voice.M4A", "audio/mp4"),
        ("clip.aac", "audio/aac"),
        ("song.flac", "audio/flac"),
        ("movie.mov", "video/quicktime"),
        ("track.mp3", "audio/mpeg"),
        ("clip.mp4", "video/mp4"),
        ("tone.wav", "audio/wav"),
        ("sample.ogg", "audio/ogg"),
        ("video.webm", "video/webm"),
        ("doc.pdf", "application/pdf"),
        ("photo.png", "image/png"),
        ("photo.jpg", "image/jpeg"),
        ("photo.jpeg", "image/jpeg"),
        ("anim.gif", "image/gif"),
        ("pic.webp", "image/webp"),
    ],
)
def test_passive_content_type_allows_canonical_media_and_pdf(name: str, expected: str) -> None:
    assert passive_content_type(name) == expected


def test_passive_content_type_accepts_opus_as_canonical_audio() -> None:
    # Platform mime databases map `.opus` to either `audio/opus` or `audio/ogg`.
    assert passive_content_type("voice.opus") in {"audio/opus", "audio/ogg"}


@pytest.mark.parametrize(
    ("guessed", "expected"),
    [
        ("audio/x-wav", "audio/wav"),
        ("audio/x-flac", "audio/flac"),
        ("audio/x-aac", "audio/aac"),
        ("audio/mp4a-latm", "audio/mp4"),
        ("audio/x-m4a", "audio/mp4"),
    ],
)
def test_passive_content_type_canonicalizes_platform_audio_aliases(
    guessed: str, expected: str
) -> None:
    def _guess(_name: str) -> tuple[str, None]:
        return guessed, None

    assert passive_content_type("clip.bin", guess_type=_guess) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("voice.m4a", "audio/mp4"),
        ("clip.aac", "audio/aac"),
        ("song.flac", "audio/flac"),
        ("movie.mov", "video/quicktime"),
        ("sample.ogg", "audio/ogg"),
    ],
)
def test_passive_content_type_falls_back_when_guess_type_returns_none(
    name: str, expected: str
) -> None:
    def _guess(_name: str) -> tuple[None, None]:
        return None, None

    assert passive_content_type(name, guess_type=_guess) == expected


@pytest.mark.parametrize(
    "name",
    ["page.html", "page.htm", "chart.svg", "app.js", "app.mjs", "doc.xhtml", "data.xml", "run.sh"],
)
def test_passive_content_type_keeps_active_types_as_octet_stream(name: str) -> None:
    assert passive_content_type(name) == "application/octet-stream"


@pytest.mark.parametrize("name", ["scan.pdf.gz", "photo.png.gz", "clip.mp4.xz", "report.pdf.bz2"])
def test_passive_content_type_does_not_name_what_is_inside_a_compressed_file(name: str) -> None:
    assert passive_content_type(name) == "application/octet-stream"
