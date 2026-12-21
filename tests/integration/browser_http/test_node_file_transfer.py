import base64
from collections.abc import Callable
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
import pytest
from pydantic import BaseModel

from base.agents.to_user.models import WorkspaceDirListing, WorkspaceFileResponse
from base.api_contracts.conversation.quote import HostChatQuote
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
_FILE = UUID("0190a000-0000-4000-9000-00000000f007")
_CONTENT = b"an attached file\x00" * 3000
_BLOB = f"{_AGENT}/attachments/{_FILE}"
_PRIOR = "b" * 64


class _Staged(BaseModel):
    received: int


class _Receipt(BaseModel):
    inbox_id: int
    inserted: bool


class _Blob(BaseModel):
    data: str
    next_offset: int | None


class _AttachmentRef(BaseModel):
    id: UUID


class _ItemMeta(BaseModel):
    attachments: list[_AttachmentRef] = []
    quote: HostChatQuote | None = None
    reply_mode: Literal["naive", "prefix", "bridge"] | None = None
    non_human_wake: bool | None = None
    explicit_visibility: bool | None = None


class _Item(BaseModel):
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


async def _upload(
    client: httpx.AsyncClient,
    *,
    file_id: UUID = _FILE,
    name: str = "request.bin",
    data: bytes = _CONTENT,
) -> None:
    offset = 0
    while offset < len(data):
        end = min(len(data), offset + 24 * 1024)
        payload = {
            "name": name,
            "sha256": sha256(data).hexdigest(),
            "size": len(data),
            "offset": offset,
            "data": base64.b64encode(data[offset:end]).decode(),
        }
        path = f"{_AGENT}/attachments/{file_id}/parts"
        reply = await client.post(path, json=payload)
        assert reply.status_code == 200, reply.text
        assert _Staged.model_validate_json(reply.content).received == end
        replay = await client.post(path, json=payload)
        assert replay.content == reply.content
        offset = end


async def _exercise_workspace(client: httpx.AsyncClient, directory: Path) -> None:
    _ = (directory / "artifact.md").write_text("# Agent report")
    _ = (directory / ".internal").write_text("not a listed resource")
    (directory / "external.md").symlink_to(directory.parent / "outside.md")
    _ = (directory.parent / "outside.md").write_text("outside workspace")
    route = f"{_AGENT}/files"
    docs = await get_when(client, f"{route}/list", lambda r: r.status_code == 200)
    assert sorted(
        entry.name for entry in WorkspaceDirListing.model_validate_json(docs.content).entries
    ) == [".internal", "artifact.md", "external.md"]
    report = await client.get(f"{route}/content", params={"path": str(directory / "artifact.md")})
    inspected = WorkspaceFileResponse.model_validate_json(report.content)
    assert inspected.content == "# Agent report" and inspected.path == "artifact.md"
    for target, expected in (
        ("../outside.md", "outside workspace"),
        (".internal", "not a listed resource"),
        ("external.md", "outside workspace"),
    ):
        allowed = await client.get(f"{route}/content", params={"path": target})
        assert allowed.status_code == 200, allowed.text
        assert WorkspaceFileResponse.model_validate_json(allowed.content).content == expected
    data = b"report content\0" * 230_000
    _ = (directory / "download.bin").write_bytes(data)
    path = f"{route}/raw"
    first = await client.get(path, params={"path": "download.bin"})
    page = WorkspaceFileChunk.model_validate_json(first.content)
    assert page.next_offset == 3 << 20
    after = {
        "path": "download.bin",
        "offset": page.next_offset,
        "version": page.version,
    }
    tail = WorkspaceFileChunk.model_validate_json((await client.get(path, params=after)).content)
    assert base64.b64decode(page.content_base64) + base64.b64decode(tail.content_base64) == data
    _ = (directory / "download.bin").write_bytes(data + b"x")
    assert (await client.get(path, params=after)).status_code == 409


async def _exercise_message(
    client: httpx.AsyncClient, workspace: Path, *, quote: HostChatQuote | None
) -> None:
    await _upload(client)
    assert not (workspace / "uploads").exists()
    owned = workspace / "uploads" / str(_FILE)
    owned.mkdir(parents=True)
    private_name = owned / ".meiva-upload-0"
    _ = private_name.write_text("Unrelated existing workspace file")
    receipt = {
        "operation_key": user_key("with-file"),
        "content": "Read the uploaded file.",
        "attachment_ids": [str(_FILE)],
        **({"quote": quote.model_dump(mode="json")} if quote is not None else {}),
    }
    path = f"{_AGENT}/inbox"
    if quote is not None:
        wrong_agent = quote.model_copy(
            update={"source_item_id": f"host-prior:{OTHER_AGENT}:{_PRIOR}"}
        )
        refused = await client.post(
            path, json={**receipt, "quote": wrong_agent.model_dump(mode="json")}
        )
        assert refused.status_code == 409
        assert _Rejection.model_validate_json(refused.content).code == "quote_unavailable"
    first = await client.post(path, json=receipt)
    replay = await client.post(path, json=receipt)
    assert (first.status_code, replay.status_code) == (200, 200), first.text
    saved, repeated = (_Receipt.model_validate_json(r.content) for r in (first, replay))
    assert saved.inbox_id == repeated.inbox_id and saved.inserted and not repeated.inserted
    changed = await client.post(
        path, json={**receipt, "attachment_ids": [], "content": "Read a different file."}
    )
    assert changed.status_code == 409
    assert (owned / "request.bin").read_bytes() == _CONTENT
    assert private_name.read_text() == "Unrelated existing workspace file"
    await _exercise_download(client)
    await _check_agent_reply(client, saved.inbox_id, quote)


async def _exercise_download(client: httpx.AsyncClient) -> None:
    download = await client.get(f"{_BLOB}")
    assert base64.b64decode(_Blob.model_validate_json(download.content).data) == _CONTENT
    other = await client.get(f"/api/agents/{OTHER_AGENT}/attachments/{_FILE}")
    assert other.status_code == 404
    discard = await client.post(f"{_BLOB}/discard")
    assert discard.status_code == 200
    assert (await client.get(f"{_BLOB}")).status_code == 200


def _turn_pair(items: list[_Item], inbox_id: int) -> tuple[_Item, _Item] | None:
    idx = next((i for i, item in enumerate(items) if item.inbox_id == inbox_id), None)
    if idx is None or items[idx].status != "completed":
        return None
    next_user = next(
        (i for i in range(idx + 1, len(items)) if items[i].inbox_id is not None), len(items)
    )
    reply = next(
        (
            item
            for item in items[idx + 1 : next_user]
            if item.kind == "assistant_message" and item.user_facing and item.status == "completed"
        ),
        None,
    )
    return None if reply is None else (items[idx], reply)


class _Rejection(BaseModel):
    code: str


async def _check_agent_reply(
    client: httpx.AsyncClient, inbox_id: int, quote: HostChatQuote | None
) -> None:
    timeline = f"{_AGENT}/timeline?limit=50"

    def ready(response: httpx.Response) -> bool:
        if response.status_code != 200:
            return False
        tl = _Timeline.model_validate_json(response.content)
        return tl.run_status == "idle" and _turn_pair(tl.items, inbox_id) is not None

    done = await get_when(client, timeline, ready)
    pair = _turn_pair(_Timeline.model_validate_json(done.content).items, inbox_id)
    assert pair is not None
    user_item, reply = pair
    assert user_item.meta.attachments[0].id == _FILE
    assert user_item.meta.quote == quote
    expected_reply = (
        "[Agent generated file](./sent-report.md)\n\n![Agent generated image](./sent-image.png)"
    )
    assert reply.payload == f"MEIVA_DISPLAY_TO_USER\n{expected_reply}"
    vis = evaluate_assistant_payload_visibility(
        reply.payload,
        reply_mode=reply.meta.reply_mode,
        non_human_wake=bool(reply.meta.non_human_wake),
        explicit_visibility=bool(reply.meta.explicit_visibility),
        source=reply.source,
    )
    assert (vis.display_text, vis.user_facing) == (expected_reply, True)
    response = await client.get(
        f"{_AGENT}/files/content",
        params={
            "path": "sent-report.md",
        },
    )
    assert (
        WorkspaceFileResponse.model_validate_json(response.content).content
        == "# Agent created this Markdown"
    )


async def _exercise_image_and_resume(
    client: httpx.AsyncClient, target: Path, *, quote: HostChatQuote | None
) -> None:
    file_id = UUID("0190a000-0000-4000-9000-00000000f008")
    fake_id = UUID("0190a000-0000-4000-9000-00000000f009")
    png = (target / "workspace" / "sent-image.png").read_bytes()
    await _upload(client, file_id=file_id, name="shot.png", data=png)
    await _upload(client, file_id=fake_id, name="not-an-image.png", data=b"File reference only")
    href = f"{_AGENT}/inbox"
    timeline = f"{_AGENT}/timeline?limit=50"
    for key, prompt, ids in (
        ("with-image", "Look at the screenshot.", [str(file_id), str(fake_id)]),
        ("after-image", "Continue the conversation.", []),
    ):
        reference = quote if key == "with-image" else None
        accepted = await client.post(
            href,
            json={
                "operation_key": user_key(key),
                "content": prompt,
                "attachment_ids": ids,
                **({"quote": reference.model_dump(mode="json")} if reference is not None else {}),
            },
        )
        assert accepted.status_code == 200, accepted.text
        inbox_id = _Receipt.model_validate_json(accepted.content).inbox_id

        def completed_latest(
            response: httpx.Response, target_inbox: int = inbox_id, expected: str = prompt
        ) -> bool:
            if response.status_code != 200:
                return False
            tl = _Timeline.model_validate_json(response.content)
            pair = _turn_pair(tl.items, target_inbox)
            return (
                tl.run_status == "idle" and pair is not None and pair[1].payload.endswith(expected)
            )

        settled = await get_when(client, timeline, completed_latest)
        pair = _turn_pair(_Timeline.model_validate_json(settled.content).items, inbox_id)
        assert pair is not None
        assert pair[0].meta.quote == reference
    assert (target / "workspace" / "uploads" / str(fake_id) / "not-an-image.png").is_file()
    launches = (target / ".claude" / "launches").read_text().splitlines()
    assert len(launches) == 1
    assert len({launch.split()[1] for launch in launches}) == 1


@pytest.mark.parametrize("with_quote", [False, True], ids=["attachment", "attachment-and-quote"])
async def test_files_and_chat_attachments_follow_the_host_over_real_http(
    tmp_path: Path,
    unused_tcp_port_factory: Callable[[], int],
    with_quote: bool,
) -> None:
    air, mini = tmp_path.resolve() / "air", tmp_path.resolve() / "mini"
    air.mkdir()
    mini.mkdir()
    air_port, mini_port, air_peer, mini_peer, gateway = (
        unused_tcp_port_factory() for _ in range(5)
    )
    ingress, target = configure_user_relay(
        air,
        mini,
        air_port,
        mini_port,
        air_peer,
        mini_peer,
        mini_peer,
    )
    async with (
        serve_fixture(air, "ingress.log", partial(start_host, air, ingress, browser_port=gateway)),
        serve_fixture(mini, "host.log", partial(start_host, mini, target)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway}",
            trust_env=False,
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
        ) as client,
    ):
        await _exercise_workspace(client, mini / "workspace")
        quote = None
        if with_quote:
            _seed_prior_item(
                mini / "state" / "agents" / str(AGENT) / "agent.db",
                f"prior:{_PRIOR}",
                "Earlier report.",
            )
            quote = HostChatQuote(
                source_item_id=f"prior:{_PRIOR}",
                role="assistant",
                text="Earlier report.",
            )
        await _exercise_message(client, mini / "workspace", quote=quote)
        await _exercise_image_and_resume(client, mini, quote=quote)


def _seed_prior_item(database: Path, item_id: str, content: str) -> None:
    with AGENT_DB.write(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "INSERT INTO timeline_items "
            "(seq, rev, item_id, kind, status, show_timestamp, payload, "
            "body_state, created_at, meta_json) "
            "VALUES (1, 1, ?, 'assistant_message', 'completed', 1, ?, "
            "'available', '2026-12-13T00:00:00+00:00', '{\"reply_mode\":\"naive\"}')",
            (item_id, content),
        )
        _ = conn.execute(
            "INSERT INTO timeline_meta (singleton, rev) VALUES (1, 1) "
            "ON CONFLICT(singleton) DO UPDATE SET rev = MAX(timeline_meta.rev, 1)"
        )
