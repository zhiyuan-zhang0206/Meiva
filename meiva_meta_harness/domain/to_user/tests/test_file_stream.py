from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from meiva_meta_harness.domain.to_user.file_hold import FileHold
from meiva_meta_harness.domain.to_user.file_stream import (
    CHUNK_BYTES,
    FileChangedError,
    FileStream,
    RangeNotSatisfiableError,
    byte_range,
    file_stream,
)
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery, open_host_file


@pytest.mark.parametrize(
    ("header", "span"),
    [
        ("bytes=2-99", (2, 10)),
        ("bytes=-3", (7, 10)),
        ("bytes=0-1,4-5", None),
    ],
)
def test_byte_range(header: str | None, span: tuple[int, int] | None) -> None:
    assert byte_range(header, 10) == span


# Python refuses to read a number this long.
@pytest.mark.parametrize("header", ["bytes=0-{}", "bytes={}-", "bytes=-{}"])
def test_byte_range_ignores_an_absurd_number(header: str) -> None:
    assert byte_range(header.format("9" * 5000), 10) is None


@pytest.mark.parametrize(("header", "size"), [("bytes=10-", 10), ("bytes=0-", 0)])
def test_byte_range_outside_the_file(header: str, size: int) -> None:
    with pytest.raises(RangeNotSatisfiableError):
        _ = byte_range(header, size)


@contextmanager
def _answer(workspace: Path, name: str, **conditions: str) -> Generator[FileStream]:
    query = FileMediaQuery.model_validate({"path": name, **conditions})
    with FileHold() as file:
        yield file_stream(open_host_file(workspace, query, file), query)


async def _body(stream: FileStream) -> bytes:
    return b"".join([part async for part in stream.chunks])


async def test_answers_whole_files_and_ranges(tmp_path: Path) -> None:
    workspace = tmp_path.resolve()
    _ = (workspace / "a b.mp4").write_bytes(b"0123456789")
    with _answer(workspace, "a b.mp4") as whole:
        assert (whole.status, whole.length, whole.content_type) == (200, 10, "video/mp4")
        assert whole.headers["Content-Disposition"] == "inline; filename*=UTF-8''a%20b.mp4"
        assert await _body(whole) == b"0123456789"
        etag = whole.headers["ETag"]

    with _answer(workspace, "a b.mp4", range="bytes=3-5", if_range=etag) as part:
        assert (part.status, part.headers["Content-Range"]) == (206, "bytes 3-5/10")
        assert await _body(part) == b"345"
    # A range of an older copy of the file is not mixed with the new one.
    with _answer(workspace, "a b.mp4", range="bytes=3-5", if_range='"older"') as stale:
        assert stale.status == 200 and await _body(stale) == b"0123456789"
    with _answer(workspace, "a b.mp4", range="bytes=10-") as beyond:
        assert beyond.status == 416 and await _body(beyond) == b""
    with _answer(workspace, "a b.mp4", range=f"bytes=0-{'9' * 5000}") as unread:
        assert unread.status == 200 and await _body(unread) == b"0123456789"


@pytest.mark.parametrize(
    ("condition", "status"),
    [
        ('"older", W/{etag}', 304),
        ('"older"', 200),
    ],
)
async def test_if_none_match(tmp_path: Path, condition: str, status: int) -> None:
    workspace = tmp_path.resolve()
    _ = (workspace / "a.mp4").write_bytes(b"0123456789")
    with _answer(workspace, "a.mp4") as first:
        etag = first.headers["ETag"]
    with _answer(workspace, "a.mp4", if_none_match=condition.format(etag=etag)) as again:
        assert again.status == status
        assert await _body(again) == (b"" if status == 304 else b"0123456789")


@pytest.mark.parametrize("change", ["rewritten", "truncated"])
async def test_a_file_changed_while_it_is_sent_is_cut_off(tmp_path: Path, change: str) -> None:
    workspace = tmp_path.resolve()
    clip = workspace / "a.mp4"
    _ = clip.write_bytes(b"A" * (2 * CHUNK_BYTES))
    with _answer(workspace, "a.mp4") as stream:
        assert await anext(stream.chunks) == b"A" * CHUNK_BYTES
        with clip.open("r+b") as file:
            if change == "truncated":
                _ = file.truncate(CHUNK_BYTES)
            else:
                _ = file.write(b"B" * (2 * CHUNK_BYTES))
        with pytest.raises(FileChangedError):
            _ = await anext(stream.chunks)


async def test_a_type_that_can_run_script_is_only_downloaded(tmp_path: Path) -> None:
    workspace = tmp_path.resolve()
    _ = (workspace / "page.html").write_text("<script></script>")
    with _answer(workspace, "page.html") as stream:
        assert stream.content_type == "application/octet-stream"
        assert stream.headers["Content-Disposition"].startswith("attachment;")
        assert "Content-Security-Policy" not in stream.headers
        assert await _body(stream) == b"<script></script>"


@pytest.mark.parametrize("name", ["page.html", "chart.svg", "app.js"])
async def test_raw_media_never_relaxes_downloads_or_active_types(tmp_path: Path, name: str) -> None:
    workspace = tmp_path.resolve()
    _ = (workspace / name).write_text("data")
    query = FileMediaQuery(path=name, download=(name == "page.html"))
    with FileHold() as file:
        stream = file_stream(open_host_file(workspace, query, file), query)
        assert stream.content_type == "application/octet-stream"
        assert stream.headers["Content-Disposition"].startswith("attachment;")
        assert "Content-Security-Policy" not in stream.headers
        assert await _body(stream) == b"data"
