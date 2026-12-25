import asyncio
import json
import stat
import sys
from pathlib import Path
from typing import cast

import pytest
from mcp import ClientSession, StdioServerParameters

from meiva_meta_harness.desktop.browser import mcp_upstream
from meiva_meta_harness.desktop.browser.mcp_upstream import (
    UPSTREAM_PACKAGE,
    UPSTREAM_VERSION,
    StoppingError,
    find_cached_upstream_entry,
    initialize_until_stop_or_timeout,
    install_upstream,
    open_upstream,
    upstream_server_params,
)


class Initializer:
    def __init__(self, *, blocked: bool = False, error: Exception | None = None) -> None:
        self.blocked = blocked
        self.error = error
        self.cancelled = False
        self.calls = 0

    async def initialize(self) -> None:
        self.calls += 1
        try:
            if self.blocked:
                await asyncio.Event().wait()
            if self.error is not None:
                raise self.error
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_initialization_reads_current_timeout_for_each_race() -> None:
    timeout = 0.01
    values: list[float] = []

    def reader() -> float:
        values.append(timeout)
        return timeout

    session = Initializer(blocked=True)
    assert values == []
    with pytest.raises(TimeoutError, match="initialize"):
        await initialize_until_stop_or_timeout(
            cast(ClientSession, session), asyncio.Event(), connect_timeout_reader=reader
        )
    assert session.cancelled
    timeout = 1.0
    session.blocked = False
    await initialize_until_stop_or_timeout(
        cast(ClientSession, session), asyncio.Event(), connect_timeout_reader=reader
    )
    assert session.calls == 2
    assert values == [0.01, 1.0]


async def test_stop_still_cancels_pending_initialization() -> None:
    stop = asyncio.Event()
    stop.set()
    session = Initializer(blocked=True)
    with pytest.raises(StoppingError):
        await initialize_until_stop_or_timeout(
            cast(ClientSession, session), stop, connect_timeout_reader=lambda: 10.0
        )
    assert session.cancelled


async def test_create_upstream_passes_reader_and_closes_failed_connect(
    tmp_path: Path,
) -> None:
    empty_cache = tmp_path / "empty-npm"
    empty_cache.mkdir()
    params = upstream_server_params(
        "http://example.test",
        env={"HOME": str(tmp_path), "NPM_CONFIG_CACHE": str(empty_cache), "PATH": ""},
        cache_roots=[empty_cache],
    )
    assert params.command == "npx"
    assert UPSTREAM_PACKAGE in params.args
    assert "http://example.test" in params.args

    marker = tmp_path / "stdio_lifecycle.txt"
    child_code = (
        "import pathlib, sys\n"
        f"marker = pathlib.Path({str(marker)!r})\n"
        "marker.write_text('opened\\n', encoding='utf-8')\n"
        "try:\n"
        "    sys.stdin.read()\n"
        "finally:\n"
        "    with marker.open('a', encoding='utf-8') as f:\n"
        "        f.write('closed\\n')\n"
    )
    reads: list[float] = []

    def timeout_reader() -> float:
        reads.append(0.05)
        return 0.05

    with pytest.raises(TimeoutError):
        await open_upstream(
            StdioServerParameters(command=sys.executable, args=["-c", child_code]),
            asyncio.Event(),
            connect_timeout_reader=timeout_reader,
        )
    assert reads == [0.05]
    assert marker.read_text(encoding="utf-8").splitlines() == ["opened", "closed"]


def _write_fake_pkg(pkg_dir: Path, *, version: str, bin_entry: str) -> Path:
    entry = pkg_dir / bin_entry
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("// fake entry\n", encoding="utf-8")
    (pkg_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "chrome-devtools-mcp",
                "version": version,
                "bin": {"chrome-devtools-mcp": bin_entry},
            }
        ),
        encoding="utf-8",
    )
    return entry


def test_find_cached_upstream_entry_matches_pin_and_rejects_escape(tmp_path: Path) -> None:
    cache_root = tmp_path / "npm-cache"
    wrong_pkg = cache_root / "_npx" / "aaa" / "node_modules" / "chrome-devtools-mcp"
    _ = _write_fake_pkg(wrong_pkg, version="0.0.1", bin_entry="build/entry.js")
    assert find_cached_upstream_entry([cache_root]) is None

    escaped_pkg = cache_root / "_npx" / "aab" / "node_modules" / "chrome-devtools-mcp"
    escaped_target = tmp_path / "outside.js"
    escaped_target.write_text("// escape\n", encoding="utf-8")
    escaped_pkg.mkdir(parents=True, exist_ok=True)
    (escaped_pkg / "package.json").write_text(
        json.dumps(
            {
                "name": "chrome-devtools-mcp",
                "version": UPSTREAM_VERSION,
                "bin": {"chrome-devtools-mcp": "../../../outside.js"},
            }
        ),
        encoding="utf-8",
    )
    assert find_cached_upstream_entry([cache_root]) is None

    good_pkg = cache_root / "_npx" / "zzz" / "node_modules" / "chrome-devtools-mcp"
    good_entry = _write_fake_pkg(
        good_pkg, version=UPSTREAM_VERSION, bin_entry="build/src/bin/chrome-devtools-mcp.js"
    )
    assert find_cached_upstream_entry([cache_root]) == good_entry.resolve()


def test_upstream_server_params_uses_direct_node_when_cached(tmp_path: Path) -> None:
    cache_root = tmp_path / "npm-cache"
    pkg_dir = cache_root / "_npx" / "slot1" / "node_modules" / "chrome-devtools-mcp"
    entry = _write_fake_pkg(
        pkg_dir, version=UPSTREAM_VERSION, bin_entry="build/src/bin/chrome-devtools-mcp.js"
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_node = fake_bin / "node"
    fake_node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_node.chmod(fake_node.stat().st_mode | stat.S_IXUSR)

    env = {
        "HOME": str(tmp_path),
        "NPM_CONFIG_CACHE": str(cache_root),
        "PATH": str(fake_bin),
        "CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS": "1",
    }
    params = upstream_server_params(
        "http://example.test:9222", explicit_pages=True, interop=True, env=env
    )
    assert params.command == str(fake_node)
    assert params.args == [
        str(entry.resolve()),
        "--browserUrl",
        "http://example.test:9222",
        "--allow-unrestricted-paths",
        "--usageStatistics=false",
        "--experimental-page-id-routing",
        "--experimental-interop-tools",
        "--experimental-structured-content",
    ]
    assert params.env is not None
    assert params.env["CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS"] == "1"


async def test_create_upstream_installs_once_and_launches_node_directly(
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "npm-cache"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    install_log = tmp_path / "install.log"
    fake_node = fake_bin / "node"
    fake_node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_node.chmod(fake_node.stat().st_mode | stat.S_IXUSR)
    fake_npm = fake_bin / "npm"
    fake_npm.write_text(
        f"""#!/bin/sh
echo "$@" >> "{install_log}"
prefix=""
while [ "$#" -gt 0 ]; do
  if [ "$1" = "--prefix" ]; then
    prefix="$2"
    shift 2
  else
    shift
  fi
done
mkdir -p "$prefix/node_modules/chrome-devtools-mcp/build/src/bin"
printf '%s\\n' '// fake' > "$prefix/node_modules/chrome-devtools-mcp/build/src/bin/chrome-devtools-mcp.js"
printf '{{"name":"chrome-devtools-mcp","version":"{UPSTREAM_VERSION}","bin":{{"chrome-devtools-mcp":"build/src/bin/chrome-devtools-mcp.js"}}}}' > "$prefix/node_modules/chrome-devtools-mcp/package.json"
""",
        encoding="utf-8",
    )
    fake_npm.chmod(fake_npm.stat().st_mode | stat.S_IXUSR)

    env = {
        "HOME": str(tmp_path),
        "NPM_CONFIG_CACHE": str(cache_root),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
    }
    captured: list[StdioServerParameters] = []

    async def fake_open(
        params: StdioServerParameters,
        stop: asyncio.Event,
        *,
        connect_timeout_reader: object,
    ) -> tuple[ClientSession, object]:
        captured.append(params)
        return cast(ClientSession, object()), object()

    _ = await mcp_upstream.create_upstream(
        "http://example.test:9222",
        asyncio.Event(),
        connect_timeout_reader=lambda: 10.0,
        env=env,
        cache_roots=[cache_root],
        opener=fake_open,  # type: ignore[arg-type]
    )
    assert len(captured) == 1
    assert captured[0].command == str(fake_node)
    assert "chrome-devtools-mcp.js" in captured[0].args[0]
    assert len(install_log.read_text(encoding="utf-8").splitlines()) == 1

    # Second launch hits the managed cache and does not invoke npm again.
    _ = await mcp_upstream.create_upstream(
        "http://example.test:9222",
        asyncio.Event(),
        connect_timeout_reader=lambda: 10.0,
        env=env,
        cache_roots=[cache_root],
        opener=fake_open,  # type: ignore[arg-type]
    )
    assert len(captured) == 2
    assert captured[1].command == str(fake_node)
    assert len(install_log.read_text(encoding="utf-8").splitlines()) == 1


async def test_install_upstream_cleans_staging_on_failure(tmp_path: Path) -> None:
    cache_root = tmp_path / "npm-cache"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_npm = fake_bin / "npm"
    fake_npm.write_text("#!/bin/sh\necho boom >&2\nexit 1\n", encoding="utf-8")
    fake_npm.chmod(fake_npm.stat().st_mode | stat.S_IXUSR)
    env = {
        "HOME": str(tmp_path),
        "NPM_CONFIG_CACHE": str(cache_root),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
    }

    with pytest.raises(RuntimeError, match="boom"):
        _ = await install_upstream(
            cache_root, env, asyncio.Event(), connect_timeout_reader=lambda: 10.0
        )
    parent = cache_root / "meiva-upstream"
    assert list(parent.iterdir()) == []
