"""Meiva code plugin cases: read wrap corrupted state field raises."""

from __future__ import annotations

import inspect
import json
import threading
from collections.abc import Generator, Sized
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TypeGuard, cast

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

import meiva
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of
from base.host.env.tests.configuration import SettingValues
from meiva.sdk_surface import install, process_context
from meiva.tests.fixtures.exec_slot import unbind_exec_turn
from meiva.tests.fixtures.scripted_chat_model import Script
from meiva_harness.features.code.tests.surface_support import (
    catalog_answering,
    install_code_surface,
)
from meiva_harness.features.code.tests.test_meiva_code_plugin import (
    get_injected_context_notes,
    make_git_repo,
    make_state_with_cwd,
)
from meiva_harness.features.code.tests.test_meiva_code_plugin import (
    load_meiva_code_plugin as load_meiva_code_plugin,
)
from meiva_harness.features.code.tests.test_meiva_code_plugin import (
    understand_script as understand_script,
)
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.catalog.provider_contract import BuildContext
from meiva_harness.sdk.understand import wiring as understand_wiring


def test_set_cwd_relative_resolves_against_current_cwd(tmp_path: Path):
    """set_cwd accepts relative path → resolve against current get_cwd()."""
    repo = tmp_path / "repo"
    repo.mkdir()
    sub = repo / "src"
    sub.mkdir()

    process_context.set_state(make_state_with_cwd(str(repo)))
    process_context.set_state_update({})
    try:
        meiva.cwd.set("src")  # relative path
        assert meiva.state_update["cwd"] == str(sub.resolve())
    finally:
        unbind_exec_turn()


# meiva:note
# meiva.shell.run starts the command in the tracked directory.
def test_shell_run_runs_in_the_logical_cwd(tmp_path: Path):
    logical_cwd = tmp_path / "logical"
    logical_cwd.mkdir()

    process_context.set_state(make_state_with_cwd(str(logical_cwd)))
    process_context.set_state_update({})
    try:
        stdout, _, _ = meiva.shell.run("pwd", timeout=30.0)
        assert Path(stdout.strip()).resolve() == logical_cwd.resolve()
        other = tmp_path / "explicit"
        other.mkdir()
        stdout, _, _ = meiva.shell.run("pwd", cwd=str(other), timeout=30.0)
        assert Path(stdout.strip()).resolve() == other.resolve()
    finally:
        unbind_exec_turn()


def test_understand_wrap_resolves_paths_against_cwd(tmp_path: Path, understand_script: Script):
    """In-turn relative paths= resolved against tracked cwd — same string same file as files.read."""
    (tmp_path / "rel.txt").write_text("cwd material", encoding="utf-8")
    process_context.set_state(make_state_with_cwd(str(tmp_path)))
    process_context.set_state_update({})
    try:
        [out] = meiva.understand([{"prompt": "p", "paths": ["rel.txt"]}])
        assert out == "ok"
        [message] = understand_script.requests[-1]
        assert message.content[0] == {"type": "text", "text": "cwd material"}
    finally:
        unbind_exec_turn()


def test_understand_wrap_outside_turn_defers_to_workspace(
    workspace: Path, understand_script: Script
):
    """Outside turn (not in_exec_turn) → workspace baseline resolution (via _resolve_for_cwd passthrough)."""
    assert not process_context.in_exec_turn()
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "f.txt").write_text("ws material", encoding="utf-8")
    meiva.understand([{"prompt": "p", "paths": ["f.txt"]}])
    [message] = understand_script.requests[-1]
    assert message.content[0] == {"type": "text", "text": "ws material"}


# meiva:note
# This binding supplies a real provider client with a loopback endpoint; the installed SDK wrap,
# core plan, provider factory and OpenAI serializer all run before the listener sees the effort.
def _wire_model(ctx: BuildContext, *, endpoint: str, client: httpx.Client) -> BaseChatModel:
    return ChatOpenAI(
        model=ctx.model,
        api_key=SecretStr(ctx.keys.require("OPENAI_API_KEY")),
        base_url=endpoint,
        http_client=client,
        use_responses_api=True,
        reasoning={"effort": ctx.resolved_effort},
        disable_streaming=True,
        timeout=ctx.timeout,
    )


_RESPONSE = {
    "id": "resp_effort",
    "object": "response",
    "created_at": 1,
    "status": "completed",
    "model": "gpt-6-sol",
    "service_tier": "default",
    "error": None,
    "output": [
        {
            "id": "msg_1",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "ok", "annotations": list[object]()}],
        }
    ],
    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
}


# meiva:note
# A Responses endpoint on a loopback port: every POST is recorded as its parsed JSON body and
# answered with one completed response.
def _is_object_set(value: object) -> TypeGuard[set[object] | frozenset[object]]:
    return isinstance(value, (set, frozenset))


@contextmanager
def _responses_endpoint() -> Generator[tuple[str, list[dict[str, object]]]]:
    received: list[dict[str, object]] = []

    class _Reply(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            payload = object_of(json.loads, self.rfile.read(length))
            assert is_object_dict(payload)
            received.append(payload)
            body = json.dumps(_RESPONSE).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            _ = self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    with ThreadingHTTPServer(("127.0.0.1", 0), _Reply) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/v1", received
        finally:
            server.shutdown()
            thread.join()


def test_understand_wrap_forwards_effort(
    model_catalog: ModelCatalog, setting_values: SettingValues
):
    with _responses_endpoint() as (endpoint, received), httpx.Client(trust_env=False) as client:
        catalog = catalog_answering(
            model_catalog,
            understand_wiring.MODELS.text,
            partial(_wire_model, endpoint=endpoint, client=client),
        )
        install.uninstall()
        install_code_surface(catalog, setting_values)
        targets: list[dict[str, str | list[str]]] = [{"prompt": "p", "text": "t"}]
        assert meiva.understand(targets) == ["ok"]
        assert meiva.understand(targets, effort="high") == ["ok"]
    efforts: list[object] = []
    for request in received:
        reasoning = request["reasoning"]
        assert is_object_dict(reasoning)
        efforts.append(reasoning["effort"])
    assert efforts == [
        "max",
        "high",
    ]
    assert cast(object, inspect.signature(meiva.understand).parameters["effort"].default) is None


def test_understand_wrap_resolves_every_entry_in_a_paths_list(
    tmp_path: Path, understand_script: Script
):
    """Each entry of a multi-file `paths` target is resolved against the tracked
    cwd — the wrap walks the list, not just the first file."""
    (tmp_path / "a.txt").write_text("material A", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("material B", encoding="utf-8")
    process_context.set_state(make_state_with_cwd(str(tmp_path)))
    process_context.set_state_update({})
    try:
        [out] = meiva.understand([{"prompt": "p", "paths": ["a.txt", "sub/b.txt"]}])
        assert out == "ok"
        [message] = understand_script.requests[-1]
        assert message.content[:3] == [
            {"type": "text", "text": "material A"},
            {"type": "text", "text": "material B"},
            {"type": "text", "text": "p"},
        ]
    finally:
        unbind_exec_turn()


def test_read_wrap_dedup_by_content_hash_across_paths(tmp_path: Path, default_home: Path):
    """Two AGENTS.md at different paths with identical content → only the first
    is auto-injected; the second is skipped by content-hash dedup. This is the
    worktree case: the worktree copy and the main repo copy share the same
    content but live at different absolute paths."""
    repo = tmp_path / "repo"
    repo.mkdir()
    make_git_repo(repo)
    # Main repo AGENTS.md
    agents_main = repo / "AGENTS.md"
    agents_main.write_text("SHARED CONTENT")
    # Worktree AGENTS.md (different path, same content)
    wt = repo / ".worktrees" / "wt1"
    wt.mkdir(parents=True)
    agents_wt = wt / "AGENTS.md"
    agents_wt.write_text("SHARED CONTENT")
    # A file deeper in the worktree — triggers walk across both AGENTS.md
    (wt / "src").mkdir()
    (wt / "src" / "foo.py").write_text("# code")

    process_context.set_state(make_state_with_cwd(str(wt / "src")))
    process_context.set_state_update({})
    try:
        meiva.files.read("foo.py")

        notes = get_injected_context_notes(meiva.state_update)
        # Only ONE injection — the second AGENTS.md has the same content hash
        assert len(notes) == 1
        assert "SHARED CONTENT" in notes[0]["content"]
        # Both paths are marked in injected_paths (the second skipped but still
        # marked so path-based check short-circuits next time)
        state_update = object_mapping(meiva.state_update)
        injected = state_update["meiva_code__injected_paths"]
        assert _is_object_set(injected)
        assert str(agents_wt.resolve()) in injected
        assert str(agents_main.resolve()) in injected
        # The hash set records the single hash
        assert "meiva_code__injected_hashes" in state_update
        hashes = state_update["meiva_code__injected_hashes"]
        assert isinstance(hashes, Sized)
        assert len(hashes) == 1
    finally:
        unbind_exec_turn()


def test_read_wrap_hash_dedup_respects_different_content(tmp_path: Path, default_home: Path):
    """Two AGENTS.md at different paths with different content → both are
    injected. Hash dedup must not collapse distinct files."""
    repo = tmp_path / "repo"
    repo.mkdir()
    make_git_repo(repo)
    agents_main = repo / "AGENTS.md"
    agents_main.write_text("MAIN CONTENT")
    wt = repo / ".worktrees" / "wt1"
    wt.mkdir(parents=True)
    agents_wt = wt / "AGENTS.md"
    agents_wt.write_text("WORKTREE CONTENT")
    (wt / "src").mkdir()
    (wt / "src" / "foo.py").write_text("# code")

    process_context.set_state(make_state_with_cwd(str(wt / "src")))
    process_context.set_state_update({})
    try:
        meiva.files.read("foo.py")

        notes = get_injected_context_notes(meiva.state_update)
        # Both injected — content differs
        assert len(notes) == 2
        contents = {e["content"] for e in notes}
        assert "MAIN CONTENT" in contents
        assert "WORKTREE CONTENT" in contents
        hashes = object_mapping(meiva.state_update)["meiva_code__injected_hashes"]
        assert isinstance(hashes, Sized)
        assert len(hashes) == 2
    finally:
        unbind_exec_turn()
