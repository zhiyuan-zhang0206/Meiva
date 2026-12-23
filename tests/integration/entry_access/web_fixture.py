"""The real web server: `ui/web` as this checkout has it, built and started as a release is."""

import asyncio
import os
import shutil
import tempfile
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from base.host.env.agent_env import GATEWAY_URL_ENV
from meiva_meta_harness.entrypoints.web_entry import resolve_web_target

_ROOT = Path(__file__).resolve().parents[3]
_WEB = _ROOT / "ui" / "web"
# The frontend's own tests import fixtures from outside `ui/web`, and the build type-checks them.
_NOT_BUILT = shutil.ignore_patterns("node_modules", ".next", "coverage", "*.test.*")


def _node() -> Path:
    found = shutil.which("node")
    if found is None or not (_WEB / "node_modules").is_dir():
        raise RuntimeError("This test builds ui/web: it needs node and `pnpm install` in ui/web")
    return Path(found).resolve()


@asynccontextmanager
async def serve_web(gateway_port: int, port: int) -> AsyncGenerator[None]:
    """Build the web server for the local entry on `gateway_port` and run it on `port`.

    The build writes the address it sends `/api` to into its output, so no build can be shared.
    """
    node = _node()
    scratch = _ROOT / "tmp"
    scratch.mkdir(exist_ok=True)
    # Inside the checkout, because Turbopack reads only below one root and `node_modules` is there.
    with tempfile.TemporaryDirectory(dir=scratch, prefix="entry-access-web-") as made:
        home = Path(made)
        web = home / "current" / "ui" / "web"
        _ = await asyncio.to_thread(shutil.copytree, _WEB, web, ignore=_NOT_BUILT)
        (web / "node_modules").symlink_to((_WEB / "node_modules").resolve())
        env = {
            "HOME": str(home),
            "PATH": f"{node.parent}{os.pathsep}{os.defpath}",
            "NODE_ENV": "production",
            "NEXT_TELEMETRY_DISABLED": "1",
            "MEIVA_TURBOPACK_ROOT": str(_ROOT),
            GATEWAY_URL_ENV: f"http://127.0.0.1:{gateway_port}",
        }
        build = await asyncio.create_subprocess_exec(
            str(node),
            "node_modules/next/dist/bin/next",
            "build",
            cwd=web,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await build.communicate()
        assert build.returncode == 0, output.decode(errors="replace")[-4000:]
        _, command, root, _ = resolve_web_target(home, port=port, node_bin=node)
        with (home / "web.log").open("wb") as log:
            server = await asyncio.create_subprocess_exec(
                *command, cwd=root, env=env, stdout=log, stderr=asyncio.subprocess.STDOUT
            )
            try:
                yield
            finally:
                if server.returncode is None:
                    server.terminate()
                _ = await server.wait()
