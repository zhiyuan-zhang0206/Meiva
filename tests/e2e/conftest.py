from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Playwright, sync_playwright

from tests.e2e._ports import FRONTEND_PORT, FRONTEND_RESERVATION, GATEWAY_URL, wait_for_port
from tests.e2e.frontend_build import build_frontend, pnpm_run
from tests.e2e.process_support import managed_proc

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def frontend_proc(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    frontend_src = _REPO_ROOT / "ui" / "web"
    if not (frontend_src / "node_modules" / "next").exists():
        pytest.skip(
            "ui/web/node_modules not installed — run `pnpm install --frozen-lockfile` in ui/web/ first"
        )
    run = tmp_path_factory.mktemp("visual-frontend")
    suffix = f"{os.getpid()}-{FRONTEND_PORT}"
    build_dir = frontend_src / ".builds" / f"build-{suffix}"
    env = {**os.environ, "NEXT_PUBLIC_API_BASE": GATEWAY_URL}

    build_frontend(
        frontend_src,
        build_dir,
        env=env,
        log=run / f"frontend-build-{suffix}.log",
    )

    FRONTEND_RESERVATION.release()
    try:
        with managed_proc(
            pnpm_run("start", "-p", str(FRONTEND_PORT)),
            cwd=str(build_dir),
            env=env,
            label="frontend",
            log_path=str(run / f"frontend-{suffix}.log"),
            receipt_path=run / f"cleanup-{suffix}.jsonl",
        ) as proc:
            wait_for_port("127.0.0.1", FRONTEND_PORT, timeout=30.0, process=proc, label="frontend")
            yield
    finally:
        with contextlib.suppress(OSError):
            shutil.rmtree(build_dir)


@pytest.fixture(scope="package")
def playwright_runtime() -> Iterator[Playwright]:
    with sync_playwright() as p:
        yield p


@pytest.fixture(scope="package")
def playwright_browser(playwright_runtime: Playwright) -> Iterator[Browser]:
    headed = os.environ.get("HEADED") == "1"
    browser = playwright_runtime.chromium.launch(headless=not headed)
    try:
        yield browser
    finally:
        browser.close()
