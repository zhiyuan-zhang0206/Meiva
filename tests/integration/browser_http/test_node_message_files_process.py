import base64
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel

from base.agents.to_user.models import WorkspaceFileResponse
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
from meiva_meta_harness.domain.timeline.visibility import evaluate_assistant_payload_visibility
from meiva_meta_harness.domain.to_user.host_workspace import WorkspaceFileChunk
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    get_when,
    serve_fixture,
    start_host,
    user_key,
)
from tests.integration.browser_http.node_user_fixture import configure_user_relay

_AGENT = f"/api/agents/{AGENT}"
_FILES = f"{_AGENT}/files"
_PRIOR = "a" * 64
_USER_PRIOR = "b" * 64
_SHOWN = "# Published file"


class _InboxReceipt(BaseModel):
    inbox_id: int


class _ItemMeta(BaseModel):
    reply_mode: Literal["naive", "prefix", "bridge"] | None = None
    non_human_wake: bool | None = None
    explicit_visibility: bool | None = None


class _Item(BaseModel):
    item_id: str
    kind: str
    status: str
    source: str | None = None
    payload: str
    inbox_id: int | None = None
    meta: _ItemMeta = _ItemMeta()

    @property
    def user_facing(self) -> bool:
        return evaluate_assistant_payload_visibility(
            self.payload,
            reply_mode=self.meta.reply_mode,
            non_human_wake=bool(self.meta.non_human_wake),
            explicit_visibility=bool(self.meta.explicit_visibility),
            source=self.source,
        ).user_facing


class _Timeline(BaseModel):
    items: list[_Item]
    run_status: str


@asynccontextmanager
async def _relay(
    root: Path, port: Callable[[], int]
) -> AsyncGenerator[tuple[httpx.AsyncClient, Path]]:
    ingress, host = root / "ingress", root / "host"
    ingress.mkdir()
    host.mkdir()
    ingress_port, host_port, ingress_peer, host_peer, gateway_port = (port() for _ in range(5))
    origin, target = configure_user_relay(
        ingress,
        host,
        ingress_port,
        host_port,
        ingress_peer,
        host_peer,
        host_peer,
    )
    async with (
        serve_fixture(
            ingress, "ingress.log", partial(start_host, ingress, origin, browser_port=gateway_port)
        ),
        serve_fixture(host, "host.log", partial(start_host, host, target)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway_port}",
            trust_env=False,
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
        ) as client,
    ):
        _ = await get_when(client, f"{_AGENT}/timeline", lambda res: res.is_success)
        yield client, host


def _seed_sources(host: Path, report: Path, download: Path) -> None:
    remote = report.as_uri().replace("file://", "file://ingress", 1)
    markdown = (
        f"[Report]({report.as_uri()}#heading)\n\n[Download]({download})"
        f"\n\n[Other machine]({remote})"
    )
    db = host / "state" / "agents" / str(AGENT) / "agent.db"
    with AGENT_DB.write(db, darwin=False, timeout_s=5.0) as conn:
        for seq, (source, kind) in enumerate(
            [(_PRIOR, "assistant_message"), (_USER_PRIOR, "user_message")], start=1
        ):
            _ = conn.execute(
                "INSERT INTO timeline_items "
                "(seq, rev, item_id, kind, status, show_timestamp, payload, "
                "body_state, created_at, meta_json) "
                "VALUES (?, ?, ?, ?, 'completed', 1, ?, "
                "'available', '2026-12-13T00:00:00+00:00', ?)",
                (
                    seq,
                    seq,
                    f"prior:{source}",
                    kind,
                    markdown,
                    '{"reply_mode":"naive"}' if kind == "assistant_message" else "{}",
                ),
            )
        _ = conn.execute(
            "INSERT INTO timeline_meta (singleton, rev) VALUES (1, 2) "
            "ON CONFLICT(singleton) DO UPDATE SET rev = MAX(timeline_meta.rev, 2)"
        )


async def _publish(client: httpx.AsyncClient, prompt: str) -> tuple[_Item, _Item | None]:
    submitted = await client.post(
        f"{_AGENT}/inbox",
        json={"operation_key": user_key(prompt), "content": prompt},
    )
    assert submitted.is_success, submitted.text
    inbox_id = _InboxReceipt.model_validate_json(submitted.content).inbox_id

    def settled(response: httpx.Response) -> bool:
        if not response.is_success:
            return False
        tl = _Timeline.model_validate_json(response.content)
        if tl.run_status != "idle":
            return False
        idx = next((i for i, item in enumerate(tl.items) if item.inbox_id == inbox_id), None)
        if idx is None or tl.items[idx].status != "completed":
            return False
        next_user = next(
            (i for i in range(idx + 1, len(tl.items)) if tl.items[i].inbox_id is not None),
            len(tl.items),
        )
        return any(
            item.kind == "assistant_message" and item.status == "completed"
            for item in tl.items[idx + 1 : next_user]
        )

    done = await get_when(client, f"{_AGENT}/timeline?limit=50", settled)
    items = _Timeline.model_validate_json(done.content).items
    idx = next(i for i, item in enumerate(items) if item.inbox_id == inbox_id)
    next_user = next(
        (i for i in range(idx + 1, len(items)) if items[i].inbox_id is not None), len(items)
    )
    reply = next(
        (
            item
            for item in items[idx + 1 : next_user]
            if item.kind == "assistant_message" and item.user_facing
        ),
        None,
    )
    return items[idx], reply


async def _assert_prior_source(
    client: httpx.AsyncClient, report: Path, download: Path, data: bytes
) -> None:
    source = f"prior:{_PRIOR}"
    params = {"path": report.as_uri() + "#heading", "source_item_id": source}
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
    params = {"path": href}
    prior = f"prior:{_PRIOR}"
    direct = await client.get(f"{_FILES}/content", params=params)
    assert direct.status_code == 200, direct.text
    assert WorkspaceFileResponse.model_validate_json(direct.content).content == _SHOWN
    for source in (
        f"prior:{_USER_PRIOR}",
        f"prior:{OTHER_AGENT}:{_PRIOR}",
        f"prior:{'0' * 64}",
    ):
        reply = await client.get(f"{_FILES}/content", params={**params, "source_item_id": source})
        assert reply.status_code == 200, reply.text
    other = await client.get(
        f"/api/agents/{OTHER_AGENT}/files/content", params={**params, "source_item_id": prior}
    )
    assert other.status_code == 404
    supplied = {**params, "source_item_id": prior}
    allowed = await client.get(f"{_FILES}/content", params={**supplied, "path": unlinked.as_uri()})
    assert allowed.status_code == 200, allowed.text
    remote = report.as_uri().replace("file://", "file://ingress", 1)
    assert (
        await client.get(f"{_FILES}/content", params={**supplied, "path": remote})
    ).status_code == 400
    listing = await client.get(f"{_FILES}/list", params={"path": str(report.parent)})
    assert listing.status_code == 200, listing.text
    assert (
        await client.get(f"{_FILES}/content", params={**params, "source_item_id": ""})
    ).status_code == 422
    assert (
        await client.get(
            f"{_FILES}/content", params=supplied, headers={"Authorization": "Bearer denied"}
        )
    ).status_code == 401


async def _assert_current_source(client: httpx.AsyncClient, report: Path) -> None:
    visible_user, visible_reply = await _publish(client, "publish a file link")
    hidden_user, hidden_reply = await _publish(client, "keep a file link private")
    assert visible_reply is not None and visible_reply.payload.count(report.as_uri()) == 1
    assert hidden_reply is None

    for source_item_id in (
        visible_reply.item_id,
        visible_user.item_id,
        hidden_user.item_id,
    ):
        reply = await client.get(
            f"{_FILES}/content",
            params={
                "path": report.as_uri() + "#heading",
                "source_item_id": source_item_id,
            },
        )
        assert reply.status_code == 200, reply.text
        assert WorkspaceFileResponse.model_validate_json(reply.content).content == _SHOWN


async def test_message_file_sources_follow_the_host_on_an_authenticated_relay(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _relay(tmp_path.resolve(), unused_tcp_port_factory) as (client, host):
        artifacts = host / "artifacts"
        artifacts.mkdir()
        worktree = host / ".codex" / "worktrees" / "fixture" / ".reports"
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
        _seed_sources(host, report, download)
        await _assert_prior_source(client, report, download, data)
        await _assert_refused_sources(client, report, unlinked)
        await _assert_current_source(client, current)


async def test_host_documents_authorize_nested_links_and_images(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _relay(tmp_path.resolve(), unused_tcp_port_factory) as (client, host):
        workspace = host / "workspace"
        external = host / ".codex" / "visualizations" / "project"
        external.mkdir(parents=True)
        report = external / "README.md"
        sibling = host / "workspaces" / "1818" / "reports" / "shared.md"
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
        secrets = host / "state" / "report.md"
        _ = secrets.write_text("private")
        safe_alias, forbidden_alias = workspace / "readme.md", workspace / "forbidden.md"
        safe_alias.symlink_to(report)
        forbidden_alias.symlink_to(secrets)
        _ = (workspace / "to_user.md").write_text(
            (workspace / "to_user.md").read_text()
            + f"\n\n[Sibling]({sibling.as_uri()}#summary)"
            + f"\n\n[Secret]({secrets.as_uri()})\n\n[Safe alias](./{safe_alias.name})"
            + f"\n\n[Forbidden alias](./{forbidden_alias.name})"
        )
        source = f"host-doc:{AGENT}:0:to-user"
        opened = await client.get(
            f"{_FILES}/content",
            params={"path": report.as_uri(), "source_item_id": source},
        )
        assert opened.status_code == 200, opened.text
        png = await client.get(
            f"{_FILES}/raw",
            params={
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
            ("plot.png", nested.as_uri(), 200),
            (f"./{safe_alias.name}", None, 200),
            (f"./{forbidden_alias.name}", None, 200),
            (secrets.as_uri(), None, 200),
        ]:
            params: dict[str, int | str] = {"path": path, "source_item_id": source}
            if via is not None:
                params["via"] = via
            result = await client.get(f"{_FILES}/content", params=params)
            assert result.status_code == status, result.text
        _ = (workspace / ".env").write_text("KEY=value")
        for path, status, code in [
            (sibling.as_uri() + "#summary", 200, None),
            ("missing.md", 404, "file_not_found"),
            (".env", 200, None),
        ]:
            params = {"path": path}
            result = await client.get(f"{_FILES}/content", params=params)
            assert result.status_code == status, result.text
            if code is not None:
                assert result.json()["code"] == code
