"""Every HTTP entry of a Host answers without opening a database on its event loop.

Each entry of the browser listener and of the control socket gets a request that its handler carries
out. The watched Hosts fail the test when they stop, if one of them opened a database on its loop."""

import asyncio
import base64
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from hashlib import sha256
from pathlib import Path

import httpx
from pydantic import JsonValue, TypeAdapter

from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import OPERATIONS
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    RUNTIME_CONFIGURE_PATH,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.table import (
    USER_SCOPED_PATH,
)
from meiva_meta_harness.browser_http.contracts import routes as entry
from meiva_meta_harness.deploy_tools.composition.tests.host.boot_fixture import signed_in_codex
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file
from meiva_meta_harness.host.net.peer_exchange import HOST_QUIESCE_PATH
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    get_when,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
    user_key,
)
from tests.integration.browser_http.node_user_fixture import configure_user_relay

_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])
_ANSWERS: JsonValue = {"expected_ids": [1], "results": [{"id": 1, "reply": "Yes"}]}
_FOCUS: JsonValue = {"client_id": "tab", "agent_uuid": None}
# The built-in schedules must not run on the machine that runs this test.
_NO_SCHEDULE: JsonValue = {"host": "mini", "scope": "machine", "id": 999}
_PATH: dict[str, str] = {
    "agent": str(AGENT),
    "attachment": "3f2b8c1e-4d5a-4b6c-9d7e-1a2b3c4d5e6f",
    "turn_id": "turn-1",
    "kind": "to-user",
    "mode": "list",
    "token": "invalid",
    "rel_path": "index.html",
}
_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
_VERIFIER = "fixture-verifier-0123456789abcdef0123456789abcdef"


class _Walk:
    """Calls the entries of one Host and remembers which ones answered as expected."""

    def __init__(self, client: httpx.AsyncClient, origin: str) -> None:
        self.client, self.origin = client, origin
        self.answered: set[tuple[str, str]] = set()

    async def __call__(
        self,
        method: str,
        template: str,
        status: int = 200,
        *,
        json: JsonValue = None,
        data: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        path = template.replace(":path", "").format(**_PATH, resource_path="mcp")
        async with self.client.stream(
            method,
            f"{self.origin}{path}",
            json=json,
            data=data,
            params=params,
            headers=headers,
        ) as reply:
            content_type = object_of(reply.headers.get, "content-type", "")
            if isinstance(content_type, str) and content_type.startswith("text/event-stream"):
                with suppress(TimeoutError):
                    async with asyncio.timeout(1):
                        _ = await anext(reply.aiter_bytes())
            else:
                _ = await reply.aread()
                assert reply.status_code == status, (method, template, reply.text)
            assert reply.status_code == status, (method, template)
        self.answered.add((method, template))
        return reply


async def _walk_the_pages(walk: _Walk) -> None:
    for template in (
        entry.AGENTS,
        entry.AGENT_CREATE_OPTIONS,
        entry.AGENT_TIMELINE,
        entry.AGENT_ACTIVITY,
        entry.AGENT_STREAM,
        entry.AGENT_WORKSPACE_DOCUMENT,
        entry.AGENT_QUESTIONS,
        entry.AGENT_STEPS,
        entry.AGENT_COMMANDS,
        entry.AGENT_FILES,
        entry.COMMANDS,
        entry.CHAT_LIVE_AGENTS_STREAM,
        entry.NOTIFICATIONS,
        entry.STATUS_BALANCES,
        entry.SCHEDULES,
        entry.HEALTHZ,
    ):
        _ = await walk("GET", template)
    _ = await walk("GET", entry.STATUS_USAGE, params={"hours": "24"})
    _ = await walk("POST", entry.STATUS_BALANCES_REFRESH)
    _ = await walk("GET", entry.AGENT_FILE_MEDIA, 404, params={"path": "absent"})
    signed = await walk("POST", entry.AGENT_PREVIEW_TOKEN, json={"path": "site/index.html"})
    url = TypeAdapter(dict[str, str]).validate_json(signed.content)["url"]
    async with httpx.AsyncClient(base_url=walk.origin, trust_env=False) as frame:
        page_html = await frame.get(url)
        assert page_html.status_code == 200 and page_html.content.startswith(b"<p>site</p>")
        assert "meiva:html-navigate" in page_html.text
        assert (
            walk.origin + url.removesuffix("site/index.html")
            in page_html.headers["content-security-policy"]
        )
        style = await frame.get(url.replace("index.html", "style.css"), headers={"Origin": "null"})
        assert style.content == b"p { color: gray; }"
        assert style.headers["access-control-allow-origin"] == "*"
        assert (await frame.get(url.replace("index.html", "escape"))).status_code == 403
    _ = await walk("GET", entry.PREVIEW_FILE, 403)
    page = {"Origin": walk.origin, "X-Meiva-Browser-Origin": walk.origin}
    _ = await walk("POST", entry.AUTH_LOGIN, headers=page)
    _ = await walk("GET", entry.AUTH_CHECK, headers=page)
    _ = await walk("POST", entry.AUTH_LOGOUT, headers=page)
    _ = await walk("POST", entry.AGENT_LABEL, json={"label": "New name"})
    _ = await walk("POST", entry.AGENT_NEST, json={"nested_under": None})
    _ = await walk("POST", entry.AGENT_FORK, 400, json={})
    _ = await walk("POST", entry.AGENT_VIEW, json={"action": "mark_chat_unread"})
    _ = await walk(
        "POST",
        entry.AGENT_QUESTION_ANSWERS,
        409,
        json={"operation_key": "answer", "answers": _ANSWERS},
    )
    _ = await walk("POST", entry.ATTENTION_FOCUS, 202, json=_FOCUS)
    _ = await walk("POST", entry.FLEET_ACTIVITY, json={})
    _ = await walk(
        "POST",
        entry.AGENT_ATTACHMENT_PARTS,
        json={
            "name": "note.txt",
            "sha256": sha256(b"note").hexdigest(),
            "size": 4,
            "offset": 0,
            "data": base64.b64encode(b"note").decode(),
        },
    )
    _ = await walk("GET", entry.AGENT_ATTACHMENT)
    _ = await walk("POST", entry.AGENT_ATTACHMENT_DISCARD)
    message: JsonValue = {"operation_key": user_key(walk.origin), "content": "Hello"}
    _ = await walk("POST", entry.AGENT_INBOX, json=message)
    _ = await walk("POST", entry.AGENT_CANCEL)


async def _walk_the_schedules(walk: _Walk) -> None:
    listed = _OBJECT.validate_json((await walk("GET", entry.SCHEDULES)).content)
    row = next(r for r in _ROWS.validate_python(listed["schedules"]) if r["host"] == "mini")
    target: dict[str, str] = {"host": "mini", "scope": "machine", "id": str(row["id"])}
    for template in (entry.SCHEDULES_ITEM, entry.SCHEDULES_RUNS, entry.SCHEDULES_LOGS):
        _ = await walk("GET", template, params=target)
    for template in (
        entry.SCHEDULES_STOP,
        entry.SCHEDULES_START,
        entry.SCHEDULES_RUN_NOW,
        entry.SCHEDULES_DELETE,
    ):
        _ = await walk("POST", template, 404, json=_NO_SCHEDULE)


async def _walk_oauth(walk: _Walk) -> None:
    for template in (entry.OAUTH_RESOURCE, entry.OAUTH_SCOPED_RESOURCE, entry.OAUTH_SERVER):
        _ = await walk("GET", template)
    resource = f"{walk.origin}{entry.MCP}"
    client = await walk(
        "POST",
        entry.OAUTH_REGISTER,
        201,
        json={"client_name": "Fixture", "redirect_uris": [_CALLBACK]},
    )
    client_id = str(_OBJECT.validate_json(client.content)["client_id"])
    challenge = base64.urlsafe_b64encode(sha256(_VERIFIER.encode()).digest()).decode().rstrip("=")
    asked = {
        "client_id": client_id,
        "redirect_uri": _CALLBACK,
        "response_type": "code",
        "scope": "mcp:cluster",
        "state": "state",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": resource,
    }
    _ = await walk("GET", entry.OAUTH_AUTHORIZE, params=asked)
    del asked["response_type"]
    # Only an Agent of a cloud session may be handed out; the refusal reads that Agent first. The
    # rest of the sign-in runs against `MemoryOAuthStore`, which refuses calls on the loop.
    _ = await walk(
        "POST",
        entry.OAUTH_AUTHORIZE,
        403,
        data={
            **asked,
            "agent_uuid": str(AGENT),
            "gateway_token": HOST_TOKEN,
            "decision": "approve",
        },
    )
    _ = await walk(
        "POST",
        entry.OAUTH_EXCHANGE,
        400,
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": "never-issued",
            "redirect_uri": _CALLBACK,
            "code_verifier": _VERIFIER,
            "resource": resource,
        },
    )


async def _walk_mcp(walk: _Walk) -> None:
    listing: JsonValue = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    _ = await walk("OPTIONS", entry.MCP, 204)
    _ = await walk("POST", entry.MCP, json=listing)
    _ = await walk("GET", entry.MCP, 403, headers={"X-Meiva-Agent-UUID": str(AGENT)})
    _ = await walk("DELETE", entry.MCP, 204)


async def _walk_the_bridge(walk: _Walk, home: Path) -> None:
    """A session joins, and its Bridge asks for its messages and reports a turn."""
    local = {"Authorization": f"Bearer {local_mcp_token_file(home).read_text().strip()}"}
    claim: JsonValue = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "claim_identity",
            "arguments": {
                "provider": "antigravity",
                "native_session_id": "cf3d03c0-eee9-48d0-af68-3ce17a497d33",
                "label": "Joined",
            },
        },
    }
    _ = await walk("POST", entry.MCP_LOCAL, json=claim, headers=local)
    bindings = await walk("GET", entry.BRIDGE_BINDINGS, headers=local)
    (scope,) = _ROWS.validate_python(_OBJECT.validate_json(bindings.content)["bindings"])
    sent = await walk.client.post(
        f"{walk.origin}/api/agents/{scope['agent_uuid']}/inbox",
        json={"operation_key": user_key("to the session"), "content": "Hello"},
    )
    assert sent.status_code == 200, sent.text
    pulled = await walk("POST", entry.BRIDGE_PULL, json=scope, headers=local)
    (item,) = _ROWS.validate_python(_OBJECT.validate_json(pulled.content)["items"])
    inbox: dict[str, JsonValue] = {**scope, "inbox_id": item["inbox_id"]}
    attachment: JsonValue = {**inbox, "attachment_id": _PATH["attachment"]}
    _ = await walk("POST", entry.BRIDGE_ATTACHMENT_READ, 403, json=attachment, headers=local)
    receipt: JsonValue = {
        **inbox,
        "operation_id": item["operation_id"],
        "receipt": {"provider": "antigravity", "native_key": "native"},
    }
    _ = await walk("POST", entry.BRIDGE_ACK, json=receipt, headers=local)

    # Peers assign the new Agent's alias asynchronously. Let it settle before the
    # status event invalidates the roster for the cold and warm reads below.
    def alias_assigned(response: httpx.Response) -> bool:
        rows = _ROWS.validate_python(_OBJECT.validate_json(response.content)["agents"])
        return any(row["agent"] == scope["agent_uuid"] and row["alias"] is not None for row in rows)

    _ = await get_when(walk.client, f"{walk.origin}{entry.AGENTS}", alias_assigned)
    status: JsonValue = {"kind": "status", "status": "idle"}
    events: JsonValue = {**scope, "record_home": str(home), "events": [status]}
    _ = await walk("POST", entry.BRIDGE_EVENTS, 204, json=events, headers=local)
    names = {key: str(value) for key, value in scope.items()}
    _ = await walk("GET", entry.BRIDGE_HINTS, params=names, headers=local)
    # Exercise both cold and warm roster passes while an attached Bridge Agent is active.
    first = _OBJECT.validate_json((await walk("GET", entry.AGENTS)).content)
    second = _OBJECT.validate_json((await walk("GET", entry.AGENTS)).content)
    assert any(
        row["agent"] == scope["agent_uuid"] for row in _ROWS.validate_python(first["agents"])
    )
    assert second == first
    _ = await walk("POST", entry.BRIDGE_ADMIN_REVOKE, 204, json={"binding_id": scope["binding_id"]})


def _control_entries() -> set[tuple[str, str]]:
    paths = {
        f"/host-local{operation.user.local_path}"
        for operation in OPERATIONS
        if operation.user is not None and operation.user.local_path is not None
    }
    others = (RUNTIME_CONFIGURE_PATH, "/host-local/cancel", "/host-local/notifications")
    return {("POST", path) for path in (*paths, *others, HOST_QUIESCE_PATH, USER_SCOPED_PATH)}


async def _walk_the_control_socket(walk: _Walk) -> None:
    agent = str(AGENT)

    async def ask(path: str, body: JsonValue, status: int = 200) -> httpx.Response:
        return await walk("POST", f"/host-local{path}", status, json=body)

    for path in (
        "/roster",
        "/create-agent-options",
        "/notifications",
        "/balances",
        "/balances/refresh",
        "/fleet-activity",
    ):
        _ = await ask(path, {})
    for path in ("/timeline", "/activity", "/questions", "/steps", "/commands"):
        _ = await ask(path, {"agent": agent})
    message: dict[str, JsonValue] = {"agent": agent, "content": "Hello"}
    _ = await ask("/inbox", {**message, "operation_key": user_key("control")})
    _ = await ask("/send", {**message, "operation_key": user_key("send"), "source": agent})
    _ = await ask("/label", {"agent": agent, "label": "Another name"})
    _ = await ask("/nest", {"agent": agent, "nested_under": None})
    _ = await ask("/fork", {"agent": agent}, 400)
    answers: JsonValue = {"agent": agent, "operation_key": "answer", "answers": _ANSWERS}
    _ = await ask("/answer_questions", answers, 409)
    _ = await ask("/attention-focus", _FOCUS, 202)
    _ = await ask("/usage", {"hours": 24})
    _ = await ask("/cancel", {"agent": agent, "turn_id": "turn-1"})
    scoped: JsonValue = {"agent": agent, "action": "timeline", "values": {"agent": agent}}
    _ = await ask("/user-scoped", scoped)
    listed = _OBJECT.validate_json((await ask("/host-schedules", {})).content)
    row = next(r for r in _ROWS.validate_python(listed["schedules"]) if r["host"] == "mini")
    schedule: JsonValue = {"host": "mini", "scope": "machine", "id": row["id"]}
    for action in ("item", "runs", "logs"):
        _ = await ask(f"/host-schedules/{action}", schedule)
    for action in ("stop", "start", "run-now", "delete"):
        _ = await ask(f"/host-schedules/{action}", _NO_SCHEDULE, 404)


async def _walk_the_births(walk: _Walk, control: _Walk) -> None:
    """Creates an Agent through each entry, sets the runtime of one, and drains the Host."""
    codex: dict[str, JsonValue] = {"harness": "codex", "model": "gpt-6.2-sol"}
    born: JsonValue = {"machine": "mini", **codex}
    made = await walk("POST", entry.AGENTS, 201, json=born)
    _ = await control("POST", "/host-local/create-agent", 201, json=born)
    agent = _OBJECT.validate_json(made.content)["agent"]
    pin: JsonValue = {"agent": agent, "override": codex}
    _ = await control("POST", RUNTIME_CONFIGURE_PATH, json=pin)
    _ = await control("POST", HOST_QUIESCE_PATH, json={})


async def test_no_entry_opens_a_database_on_the_loop(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    air, mini, air_peer, mini_peer, air_web, mini_web = (
        unused_tcp_port_factory() for _ in range(6)
    )
    origin, host = configure_user_relay(source, target, air, mini, air_peer, mini_peer, mini_peer)
    site = target / "workspace" / "site"
    site.mkdir()
    _ = (site / "index.html").write_text("<p>site</p>")
    _ = (site / "style.css").write_text("p { color: gray; }")
    (site / "escape").symlink_to(host)
    workspaces = target / "workspaces"
    workspaces.mkdir(mode=0o700)
    document = read_node_document(target, host)
    document.update(
        enable_sdk=True,
        codex=str(signed_in_codex(target)),
        antigravity="/usr/bin/false",
        workspace_root=str(workspaces),
    )
    save_node_config(target, host, document)

    def web(port: int) -> str:
        return f"http://127.0.0.1:{port}"

    async with (
        serve_fixture(
            target,
            "host.log",
            partial(start_host, target, host, browser_port=mini_web),
        ),
        serve_fixture(
            source,
            "ingress.log",
            partial(start_host, source, origin, browser_port=air_web),
        ),
        httpx.AsyncClient(
            headers={"Authorization": f"Bearer {HOST_TOKEN}"}, trust_env=False, timeout=30
        ) as client,
    ):
        # `mini` runs the Agent; `air` asks it as a peer.
        here, there = _Walk(client, web(mini_web)), _Walk(client, web(air_web))
        for walk in (here, there):
            _ = await get_when(
                client, f"{walk.origin}/api/agents/{AGENT}/timeline", lambda r: r.status_code == 200
            )
            await _walk_the_pages(walk)
        control = _Walk(client, web(mini))
        await _walk_the_control_socket(control)
        await _walk_the_schedules(here)
        await _walk_oauth(here)
        await _walk_mcp(here)
        await _walk_the_bridge(here, target)
        await _walk_the_births(here, control)
        assert here.answered == set(entry.BROWSER_ROUTES)
        assert control.answered == _control_entries()
