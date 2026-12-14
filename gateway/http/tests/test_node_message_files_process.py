import base64
import json
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel, JsonValue, TypeAdapter

from base.agents.to_user.models import WorkspaceFileResponse
from base.agents.to_user.owner_workspace import WorkspaceFileChunk
from base.cluster.authority.peer_contract.tests.signing import AGENT, OTHER_AGENT
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    get_when,
    operator_key,
    serve_fixture,
    start_gateway,
    start_owner,
)
from gateway.http.tests.node_operator_fixture import configure_operator_relay
from gateway.http.tests.test_node_operator_relay_process import seed_prior_chat

_AGENT = f"/api/node/agents/{AGENT}"
_FILES = f"{_AGENT}/files"
_PRIOR = "a" * 64
_USER_PRIOR = "b" * 64
_SHOWN = "# Published file"
_VALUES = TypeAdapter(dict[str, JsonValue])
_AGENTS = TypeAdapter(list[dict[str, JsonValue]])


class _Turn(BaseModel):
    inbox_id: int
    input: str
    status: str
    reply: str | None
    publication_id: int | None = None


class _Timeline(BaseModel):
    entries: list[_Turn]


@asynccontextmanager
async def _relay(
    root: Path, port: Callable[[], int], actions: list[str]
) -> AsyncGenerator[tuple[httpx.AsyncClient, Path]]:
    ingress, owner = root / "ingress", root / "owner"
    ingress.mkdir()
    owner.mkdir()
    ingress_port, owner_port, ingress_peer, owner_peer, gateway_port = (port() for _ in range(5))
    origin, target = configure_operator_relay(
        ingress,
        owner,
        ingress_port,
        owner_port,
        ingress_peer,
        owner_peer,
        owner_peer,
        actions=actions,
    )
    cfg = _VALUES.validate_json(target.read_bytes())
    cfg["antigravity_home"] = str(owner)
    [profile] = _AGENTS.validate_python(cfg["agents"])
    profile["user_delivery_mode"] = "prefix"
    cfg["agents"] = [profile]
    _ = target.write_text(json.dumps(cfg))
    async with (
        serve_fixture(ingress, "ingress.log", partial(start_owner, ingress, origin)),
        serve_fixture(owner, "owner.log", partial(start_owner, owner, target)),
        serve_fixture(
            ingress, "gateway.log", partial(start_gateway, ingress, gateway_port, ingress_port)
        ),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
    ):
        resource = "timeline" if "timeline" in actions else "files/list"
        _ = await get_when(client, f"{_AGENT}/{resource}?generation=0", lambda res: res.is_success)
        yield client, owner


def _seed_sources(owner: Path, report: Path, download: Path) -> None:
    remote = report.as_uri().replace("file://", "file://ingress", 1)
    markdown = (
        f"[Report]({report.as_uri()}#heading)\n\n[Download]({download})"
        f"\n\n[Other machine]({remote})"
    )
    seed_prior_chat(
        owner / "state" / "agents" / str(AGENT) / "agent.db",
        [
            {"id": source, "role": role, "content": markdown, "created_at": "2026-12-13T00:00:00Z"}
            for source, role in [(_PRIOR, "assistant"), (_USER_PRIOR, "user")]
        ],
    )


async def _publish(client: httpx.AsyncClient, prompt: str) -> _Turn:
    submitted = await client.post(
        f"{_AGENT}/inbox",
        params={"generation": 0},
        json={"operation_key": operator_key(prompt), "content": prompt},
    )
    assert submitted.is_success, submitted.text

    def settled(response: httpx.Response) -> bool:
        return response.is_success and any(
            entry.input == prompt and entry.status == "completed"
            for entry in _Timeline.model_validate_json(response.content).entries
        )

    done = await get_when(client, f"{_AGENT}/timeline?generation=0&order=desc", settled)
    return next(
        row for row in _Timeline.model_validate_json(done.content).entries if row.input == prompt
    )


async def _assert_prior_source(
    client: httpx.AsyncClient, report: Path, download: Path, data: bytes
) -> None:
    source = f"owner-prior:{AGENT}:{_PRIOR}"
    params = {"generation": 0, "path": report.as_uri() + "#heading", "source_item_id": source}
    page = await client.get(f"{_FILES}/content", params=params)
    assert page.is_success, page.text
    assert WorkspaceFileResponse.model_validate_json(page.content).content == _SHOWN

    path = {**params, "path": str(download)}
    raw = await client.get(f"{_FILES}/raw", params=path)
    assert raw.is_success, raw.text
    first = WorkspaceFileChunk.model_validate_json(raw.content)
    assert first.next_offset is not None
    cursor = {**path, "offset": first.next_offset, "version": first.version}
    tail = await client.get(f"{_FILES}/raw", params=cursor)
    assert tail.is_success, tail.text
    last = WorkspaceFileChunk.model_validate_json(tail.content)
    assert last.next_offset is None
    assert base64.b64decode(first.content_base64) + base64.b64decode(last.content_base64) == data
    _ = download.write_bytes(data + b"changed")
    assert (await client.get(f"{_FILES}/raw", params=cursor)).status_code == 409


async def _assert_refused_sources(client: httpx.AsyncClient, report: Path, unlinked: Path) -> None:
    href = report.as_uri() + "#heading"
    params = {"generation": 0, "path": href}
    prior = f"owner-prior:{AGENT}:{_PRIOR}"
    assert (await client.get(f"{_FILES}/content", params=params)).status_code == 403
    for source in (
        f"owner-prior:{AGENT}:{_USER_PRIOR}",
        f"owner-prior:{OTHER_AGENT}:{_PRIOR}",
        f"owner-prior:{AGENT}:{'0' * 64}",
    ):
        reply = await client.get(f"{_FILES}/content", params={**params, "source_item_id": source})
        assert reply.status_code == 404, reply.text
    other = await client.get(
        f"/api/node/agents/{OTHER_AGENT}/files/content", params={**params, "source_item_id": prior}
    )
    assert other.status_code == 404
    supplied = {**params, "source_item_id": prior}
    refused = await client.get(f"{_FILES}/content", params={**supplied, "path": unlinked.as_uri()})
    assert refused.status_code == 403
    remote = report.as_uri().replace("file://", "file://ingress", 1)
    assert (
        await client.get(f"{_FILES}/content", params={**supplied, "path": remote})
    ).status_code == 403
    assert (await client.get(f"{_FILES}/list", params=supplied)).status_code == 403
    assert (
        await client.get(f"{_FILES}/content", params={**params, "source_item_id": ""})
    ).status_code == 422
    assert (
        await client.get(
            f"{_FILES}/content", params=supplied, headers={"Authorization": "Bearer denied"}
        )
    ).status_code == 401


async def _assert_current_source(client: httpx.AsyncClient, report: Path) -> None:
    visible = await _publish(client, "publish a file link")
    hidden = await _publish(client, "keep a file link private")
    assert visible.publication_id is not None and (visible.reply or "").count(report.as_uri()) == 1
    assert hidden.publication_id is None and hidden.reply is None

    for inbox_id, role, status in (
        (visible.inbox_id, 1, 200),
        (visible.inbox_id, 0, 404),
        (hidden.inbox_id, 1, 404),
    ):
        reply = await client.get(
            f"{_FILES}/content",
            params={
                "generation": 0,
                "path": report.as_uri() + "#heading",
                "source_item_id": f"owner-live:{AGENT}:0:{inbox_id}:{role}",
            },
        )
        assert reply.status_code == status, reply.text
        if status == 200:
            assert WorkspaceFileResponse.model_validate_json(reply.content).content == _SHOWN


async def test_message_file_sources_follow_the_owner_on_an_authenticated_relay(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _relay(
        tmp_path.resolve(), unused_tcp_port_factory, ["timeline", "send", "workspace_files"]
    ) as (client, owner):
        artifacts = owner / "artifacts"
        artifacts.mkdir()
        worktree = owner / ".codex" / "worktrees" / "fixture" / ".reports"
        worktree.mkdir(parents=True)
        report = worktree / f"prior report {chr(0x6D4B)}.md"
        current = artifacts / "live report.md"
        unlinked = artifacts / "unlinked.md"
        download = artifacts / "download.bin"
        data = b"downloaded from the owning node" * 110_000
        for file in (report, current):
            _ = file.write_text(_SHOWN)
        unlinked.symlink_to(report)
        _ = download.write_bytes(data)
        _seed_sources(owner, report, download)
        await _assert_prior_source(client, report, download, data)
        await _assert_refused_sources(client, report, unlinked)
        await _assert_current_source(client, current)


@pytest.mark.parametrize(
    "actions", [["timeline"], ["workspace_files"]], ids=["timeline-only", "files-only"]
)
async def test_message_file_sources_require_both_grants_and_preserve_ordinary_reads(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int], actions: list[str]
) -> None:
    async with _relay(tmp_path.resolve(), unused_tcp_port_factory, actions) as (client, owner):
        report = owner / "report.md"
        _ = report.write_text(_SHOWN)
        _seed_sources(owner, report, report)
        linked = await client.get(
            f"{_FILES}/content",
            params={
                "generation": 0,
                "path": report.as_uri() + "#heading",
                "source_item_id": f"owner-prior:{AGENT}:{_PRIOR}",
            },
        )
        assert linked.status_code == 404
        _ = (owner / "workspace" / "ordinary.md").write_text(_SHOWN)
        ordinary = await client.get(
            f"{_FILES}/content", params={"generation": 0, "path": "ordinary.md"}
        )
        assert ordinary.status_code == (200 if actions == ["workspace_files"] else 404)


async def test_owner_documents_authorize_nested_links_and_images(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _relay(
        tmp_path.resolve(), unused_tcp_port_factory, ["workspace_document", "workspace_files"]
    ) as (client, owner):
        workspace = owner / "workspace"
        external = owner / ".codex" / "visualizations" / "project"
        external.mkdir(parents=True)
        report = external / "README.md"
        sibling = owner / "workspaces" / "1818" / "reports" / "shared.md"
        sibling.parent.mkdir(parents=True)
        _ = sibling.write_text(_SHOWN)
        nested = external / "review \u5de5\u4f5c.md"
        detail = external / ".detail" / "more.md"
        detail.parent.mkdir()
        _ = detail.write_text("Nested fixture")
        _ = nested.write_text(f"[More](.detail/{detail.name})")
        image = external / "plot.png"
        _ = image.write_bytes(b"image fixture")
        _ = report.write_text(
            f'[Details]({nested.name.replace(" ", "%20")}#L10-20)\n<img src="./plot.png">'
        )
        _ = (workspace / "to_user.md").write_text(f'<a href="{report.as_uri()}">README</a>')
        _ = (workspace / "ongoing.md").write_text(f"[Sibling]({sibling.as_uri()}#summary)")
        secrets = owner / "state" / "report.md"
        _ = secrets.write_text("private")
        safe_alias, forbidden_alias = workspace / "readme.md", workspace / "forbidden.md"
        safe_alias.symlink_to(report)
        forbidden_alias.symlink_to(secrets)
        _ = (workspace / "to_user.md").write_text(
            (workspace / "to_user.md").read_text()
            + f"\n\n[Secret]({secrets.as_uri()})\n\n[Safe alias](./{safe_alias.name})"
            + f"\n\n[Forbidden alias](./{forbidden_alias.name})"
        )
        source = f"owner-doc:{AGENT}:0:to-user"
        opened = await client.get(
            f"{_FILES}/content",
            params={"generation": 0, "path": report.as_uri(), "source_item_id": source},
        )
        assert opened.status_code == 200, opened.text
        png = await client.get(
            f"{_FILES}/raw",
            params={
                "generation": 0,
                "path": "./plot.png",
                "source_item_id": source,
                "via": report.as_uri(),
            },
        )
        assert png.status_code == 200, png.text
        assert WorkspaceFileChunk.model_validate_json(png.content).content_type == "image/png"
        deepest = await client.get(
            f"{_FILES}/content",
            params={
                "generation": 0,
                "path": ".detail/more.md",
                "source_item_id": source,
                "via": [report.as_uri(), nested.name.replace(" ", "%20")],
            },
        )
        assert deepest.status_code == 200, deepest.text
        assert (
            WorkspaceFileResponse.model_validate_json(deepest.content).content == "Nested fixture"
        )
        for path, via, status in [
            (nested.name.replace(" ", "%20") + "#L10-20", report.as_uri(), 200),
            ("plot.png", nested.as_uri(), 403),
            (f"./{safe_alias.name}", None, 200),
            (f"./{forbidden_alias.name}", None, 403),
            (secrets.as_uri(), None, 403),
        ]:
            params: dict[str, int | str] = {"generation": 0, "path": path, "source_item_id": source}
            if via is not None:
                params["via"] = via
            result = await client.get(f"{_FILES}/content", params=params)
            assert result.status_code == status, result.text
        for path, generation, status, code in [
            (sibling.as_uri() + "#summary", 0, 200, None),
            ("missing.md", 0, 404, "file_not_found"),
            (".env", 0, 403, "file_outside_scope"),
            ("missing.md", 1, 409, None),
        ]:
            params = {"generation": generation, "path": path}
            if status == 200:
                params["source_item_id"] = f"owner-doc:{AGENT}:0:ongoing"
            result = await client.get(f"{_FILES}/content", params=params)
            assert result.status_code == status, result.text
            if code is not None:
                assert result.json()["code"] == code
