from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from meiva_meta_harness.domain.to_user.file_hold import FileHold
from meiva_meta_harness.domain.to_user.file_stream import (
    CHUNK_BYTES,
    HTML_QUOTE_BRIDGE_SCRIPT,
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


@pytest.mark.parametrize("name", ["page.html", "report.HTM"])
async def test_html_preview_renders_inline_under_opaque_sandbox_csp(
    tmp_path: Path, name: str
) -> None:
    workspace = tmp_path.resolve()
    body = b"<!doctype html><h1>Preview</h1>"
    _ = (workspace / name).write_bytes(body)
    query = FileMediaQuery(path=name, preview=True)
    with FileHold() as file:
        stream = file_stream(open_host_file(workspace, query, file), query)
        assert stream.content_type == "text/html; charset=utf-8"
        assert stream.headers["Content-Disposition"].startswith("inline;")
        csp = stream.headers["Content-Security-Policy"]
        assert "sandbox allow-scripts" in csp
        assert "allow-same-origin" not in csp
        assert "allow-top-navigation" not in csp
        assert "connect-src 'none'" in csp
        assert "frame-ancestors 'self'" in csp
        assert stream.headers["X-Content-Type-Options"] == "nosniff"
        assert stream.headers["Cross-Origin-Resource-Policy"] == "same-origin"
        expected = body + HTML_QUOTE_BRIDGE_SCRIPT
        assert stream.length == len(expected)
        assert await _body(stream) == expected


@pytest.mark.parametrize("name", ["page.html", "report.HTM"])
async def test_html_preview_range_etag_and_if_none_match(tmp_path: Path, name: str) -> None:
    workspace = tmp_path.resolve()
    body = b"<!doctype html><h1>Preview</h1>"
    _ = (workspace / name).write_bytes(body)
    query = FileMediaQuery(path=name, preview=True)
    download_query = FileMediaQuery(path=name, download=True)
    with FileHold() as raw_file:
        raw = file_stream(open_host_file(workspace, download_query, raw_file), download_query)
        assert await _body(raw) == body
        assert raw.length == len(body)
        raw_etag = raw.headers["ETag"]
    with FileHold() as preview_file:
        preview = file_stream(open_host_file(workspace, query, preview_file), query)
        preview_etag = preview.headers["ETag"]
    assert raw_etag != preview_etag
    expected = body + HTML_QUOTE_BRIDGE_SCRIPT

    total = len(expected)
    boundary = len(body)
    for header, start, stop in [
        (f"bytes={boundary - 5}-{boundary + 10}", boundary - 5, boundary + 11),
        (f"bytes={boundary + 2}-{boundary + 15}", boundary + 2, boundary + 16),
        ("bytes=-12", total - 12, total),
    ]:
        ranged_query = FileMediaQuery(path=name, preview=True, range=header, if_range=preview_etag)
        with FileHold() as file:
            part = file_stream(open_host_file(workspace, ranged_query, file), ranged_query)
            assert part.status == 206
            assert part.headers["Content-Range"] == f"bytes {start}-{stop - 1}/{total}"
            assert part.length == stop - start
            assert await _body(part) == expected[start:stop]

    with FileHold() as file:
        oob_query = FileMediaQuery(path=name, preview=True, range=f"bytes={total}-")
        beyond = file_stream(open_host_file(workspace, oob_query, file), oob_query)
        assert beyond.status == 416
        assert beyond.headers["Content-Range"] == f"bytes */{total}"
        assert await _body(beyond) == b""

    with FileHold() as stale_file:
        stale_query = FileMediaQuery(path=name, preview=True, if_none_match=raw_etag)
        not_cached = file_stream(open_host_file(workspace, stale_query, stale_file), stale_query)
        assert not_cached.status == 200
    with FileHold() as cached_file:
        cached_query = FileMediaQuery(path=name, preview=True, if_none_match=preview_etag)
        cached = file_stream(open_host_file(workspace, cached_query, cached_file), cached_query)
        assert cached.status == 304


@pytest.mark.parametrize("name", ["page.html", "chart.svg", "app.js"])
async def test_preview_never_relaxes_downloads_or_non_html_types(tmp_path: Path, name: str) -> None:
    workspace = tmp_path.resolve()
    _ = (workspace / name).write_text("data")
    query = FileMediaQuery(path=name, preview=True, download=(name == "page.html"))
    with FileHold() as file:
        stream = file_stream(open_host_file(workspace, query, file), query)
        assert stream.content_type == "application/octet-stream"
        assert stream.headers["Content-Disposition"].startswith("attachment;")
        assert "Content-Security-Policy" not in stream.headers
        assert await _body(stream) == b"data"
