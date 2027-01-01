"""Exercise the model ARP commands in a fresh interpreter with the SDK blocked."""

from __future__ import annotations

import importlib.abc
import subprocess
import sys
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import override

from base.api_contracts.harness.arp.jsonl import (
    ModelCatalogView,
    ModelsRequest,
    SDKModelResult,
    UnderstandRequest,
    UnderstandTarget,
    WebReadRequest,
    dump_frame,
)
from base.api_contracts.harness.model.reasoning_effort import ReasoningEffort
from base.host.env.agent_env import HOST_SDK_SOCKET_ENV
from base.host.env.tests.configuration import model_overrides


def _invoke(
    command: str,
    request: ModelsRequest | UnderstandRequest | WebReadRequest,
    home: Path,
    *,
    https_proxy: str = "",
) -> bytes:
    proc = subprocess.run(  # noqa: S603 — fixed interpreter, script, and test command
        [sys.executable, "-I", str(Path(__file__).resolve()), command],
        input=dump_frame(request),
        cwd=home,
        env={
            "HOME": str(home),
            "MEIVA_HOME": str(home),
            HOST_SDK_SOCKET_ENV: str(home / "host-sdk.sock"),
            "https_proxy": https_proxy,
        },
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode()
    return proc.stdout


def test_model_catalog_cli_does_not_import_the_sdk(tmp_path: Path) -> None:
    request = ModelsRequest(version=3, type="models", meiva_home=tmp_path)

    result = ModelCatalogView.model_validate_json(_invoke("--models", request, tmp_path))

    assert "deepseek-flash" in result.models
    assert result.credentials["deepseek-flash"] == "DEEPSEEK_API_KEY"
    for model in ("grok-4.7", "grok-5-beta"):
        assert model in result.models
        assert result.credentials[model] == "XAI_API_KEY"


def test_understand_cli_reaches_the_provider_without_importing_the_sdk(tmp_path: Path) -> None:
    request = UnderstandRequest(
        version=3,
        type="understand",
        meiva_home=tmp_path,
        credentials={},
        overrides=model_overrides(),
        timezone="UTC",
        effort=None,
        max_concurrent=1,
        workspace=tmp_path,
        output_directory=None,
        targets=(UnderstandTarget(prompt="Summarize", text="Text", paths=None),),
    )

    result = SDKModelResult.model_validate_json(_invoke("--sdk-model", request, tmp_path))

    assert result.answers == ()
    assert result.error is not None
    assert "DEEPSEEK_API_KEY" in result.error


def test_web_read_cli_reaches_the_reader_without_importing_the_sdk(tmp_path: Path) -> None:
    destinations: list[str] = []

    class RejectConnect(BaseHTTPRequestHandler):
        def do_CONNECT(self) -> None:
            destinations.append(self.path)
            self.send_error(403, "Reader unavailable in this test")

    request = WebReadRequest(
        version=3,
        type="web_read",
        meiva_home=tmp_path,
        credentials={},
        overrides=model_overrides(),
        timezone="UTC",
        effort=ReasoningEffort.NONE,
        max_concurrent=1,
        targets=(("https://example.com", "Summarize"),),
        max_chars=1_000,
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), RejectConnect) as proxy:
        thread = threading.Thread(
            target=proxy.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            reply = _invoke(
                "--sdk-model",
                request,
                tmp_path,
                https_proxy=f"http://127.0.0.1:{proxy.server_address[1]}",
            )
        finally:
            proxy.shutdown()
            thread.join(timeout=5)

    result = SDKModelResult.model_validate_json(reply)
    assert destinations and set(destinations) == {"r.jina.ai:443"}
    assert result.answers == ()
    assert result.error is not None
    assert "403 Reader unavailable in this test" in result.error


class _BlockSDK(importlib.abc.MetaPathFinder):
    @override
    def find_spec(
        self, fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> None:
        if fullname.partition(".")[0] == "meiva":
            raise AssertionError(f"Harness model command tried to import {fullname}")


if __name__ == "__main__":
    assert "meiva" not in sys.modules
    sys.meta_path.insert(0, _BlockSDK())

    from meiva_harness.cli import main

    raise SystemExit(main())
