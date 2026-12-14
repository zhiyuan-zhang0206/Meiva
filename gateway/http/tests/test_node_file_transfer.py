import base64
from collections.abc import Callable
from functools import partial
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import BaseModel

from base.agents.messages.quote import OwnerChatQuote
from base.agents.to_user.models import WorkspaceDirListing, WorkspaceFileResponse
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
_FILE = UUID("01973f67-f008-4312-9912-f4504eca5ff1")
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


class _Turn(BaseModel):
    status: str
    attachments: list[_AttachmentRef] = []
    quote: OwnerChatQuote | None = None
    reply: str | None = None


class _Timeline(BaseModel):
    entries: list[_Turn]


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
        path = f"{_AGENT}/attachments/{file_id}/parts?generation=0"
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
    docs = await get_when(client, f"{route}/list?generation=0", lambda r: r.status_code == 200)
    assert [
        entry.name for entry in WorkspaceDirListing.model_validate_json(docs.content).entries
    ] == ["artifact.md"]
    report = await client.get(
        f"{route}/content", params={"generation": 0, "path": str(directory / "artifact.md")}
    )
    inspected = WorkspaceFileResponse.model_validate_json(report.content)
    assert inspected.content == "# Agent report" and inspected.path == "artifact.md"
    for forbidden in ("../outside.md", ".internal", "external.md"):
        refused = await client.get(f"{route}/content", params={"generation": 0, "path": forbidden})
        assert refused.status_code == 403
        assert refused.json()["code"] == "file_outside_scope"
    data = b"report content\0" * 230_000
    _ = (directory / "download.bin").write_bytes(data)
    path = f"{route}/raw"
    first = await client.get(path, params={"generation": 0, "path": "download.bin"})
    page = WorkspaceFileChunk.model_validate_json(first.content)
    assert page.next_offset == 3 << 20
    after = {
        "generation": 0,
        "path": "download.bin",
        "offset": page.next_offset,
        "version": page.version,
    }
    tail = WorkspaceFileChunk.model_validate_json((await client.get(path, params=after)).content)
    assert base64.b64decode(page.content_base64) + base64.b64decode(tail.content_base64) == data
    _ = (directory / "download.bin").write_bytes(data + b"x")
    assert (await client.get(path, params=after)).status_code == 409


async def _exercise_message(
    client: httpx.AsyncClient, workspace: Path, *, quote: OwnerChatQuote | None
) -> None:
    await _upload(client)
    assert not (workspace / "uploads").exists()
    owned = workspace / "uploads" / str(_FILE)
    owned.mkdir(parents=True)
    private_name = owned / ".meiva-upload-0"
    _ = private_name.write_text("Unrelated existing workspace file")
    receipt = {
        "operation_key": operator_key("with-file"),
        "content": "Read the uploaded file.",
        "attachment_ids": [str(_FILE)],
        **({"quote": quote.model_dump(mode="json")} if quote is not None else {}),
    }
    path = f"{_AGENT}/inbox?generation=0"
    if quote is not None:
        wrong_agent = quote.model_copy(
            update={"source_item_id": f"owner-prior:{OTHER_AGENT}:{_PRIOR}"}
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
    await _check_agent_reply(client, quote)


async def _exercise_download(client: httpx.AsyncClient) -> None:
    download = await client.get(f"{_BLOB}?generation=0")
    assert base64.b64decode(_Blob.model_validate_json(download.content).data) == _CONTENT
    other = await client.get(f"/api/node/agents/{OTHER_AGENT}/attachments/{_FILE}?generation=0")
    assert other.status_code == 404
    wrong_generation = await client.get(f"{_BLOB}?generation=1")
    assert wrong_generation.status_code == 409
    discard = await client.post(f"{_BLOB}/discard?generation=0")
    assert discard.status_code == 200
    assert (await client.get(f"{_BLOB}?generation=0")).status_code == 200


def _has_completed_turn(response: httpx.Response) -> bool:
    if response.status_code != 200:
        return False
    return any(
        row.status == "completed" for row in _Timeline.model_validate_json(response.content).entries
    )


class _Rejection(BaseModel):
    code: str


async def _check_agent_reply(client: httpx.AsyncClient, quote: OwnerChatQuote | None) -> None:
    timeline = f"{_AGENT}/timeline?generation=0&order=desc"
    done = await get_when(
        client,
        timeline,
        _has_completed_turn,
    )
    [turn] = _Timeline.model_validate_json(done.content).entries
    assert turn.attachments[0].id == _FILE
    assert turn.quote == quote
    assert turn.reply == (
        "[Agent generated file](./sent-report.md)\n\n![Agent generated image](./sent-image.png)"
    )
    response = await client.get(
        f"{_AGENT}/files/content",
        params={
            "generation": 0,
            "path": "sent-report.md",
        },
    )
    assert (
        WorkspaceFileResponse.model_validate_json(response.content).content
        == "# Agent created this Markdown"
    )


async def _exercise_image_and_resume(
    client: httpx.AsyncClient, target: Path, *, quote: OwnerChatQuote | None
) -> None:
    file_id = UUID("01973f67-f008-4312-9912-f4504eca5ff2")
    fake_id = UUID("01973f67-f008-4312-9912-f4504eca5ff3")
    png = (target / "workspace" / "sent-image.png").read_bytes()
    await _upload(client, file_id=file_id, name="shot.png", data=png)
    await _upload(client, file_id=fake_id, name="not-an-image.png", data=b"File reference only")
    href = f"{_AGENT}/inbox?generation=0"
    timeline = f"{_AGENT}/timeline?generation=0&order=desc"
    for key, prompt, ids in (
        ("with-image", "Look at the screenshot.", [str(file_id), str(fake_id)]),
        ("after-image", "Continue the conversation.", []),
    ):
        reference = quote if key == "with-image" else None
        accepted = await client.post(
            href,
            json={
                "operation_key": operator_key(key),
                "content": prompt,
                "attachment_ids": ids,
                **({"quote": reference.model_dump(mode="json")} if reference is not None else {}),
            },
        )
        assert accepted.status_code == 200, accepted.text

        def completed_latest(response: httpx.Response, expected: str = prompt) -> bool:
            if response.status_code != 200:
                return False
            row = _Timeline.model_validate_json(response.content).entries[0]
            return row.status == "completed" and (row.reply or "").endswith(expected)

        settled = await get_when(client, timeline, completed_latest)
        row = _Timeline.model_validate_json(settled.content).entries[0]
        assert row.quote == reference
    assert (target / "workspace" / "uploads" / str(fake_id) / "not-an-image.png").is_file()
    launches = (target / "claude-config" / "launches").read_text().splitlines()
    assert len(launches) == 3
    assert len({launch.split()[1] for launch in launches}) == 1


@pytest.mark.parametrize("with_quote", [False, True], ids=["attachment", "attachment-and-quote"])
async def test_files_and_chat_attachments_follow_the_signed_owner_over_real_http(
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
    ingress, target = configure_operator_relay(
        air,
        mini,
        air_port,
        mini_port,
        air_peer,
        mini_peer,
        mini_peer,
        actions=["timeline", "send", "workspace_files", "attachment"],
    )
    async with (
        serve_fixture(air, "ingress.log", partial(start_owner, air, ingress)),
        serve_fixture(mini, "owner.log", partial(start_owner, mini, target)),
        serve_fixture(air, "gateway.log", partial(start_gateway, air, gateway, air_port)),
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{gateway}",
            trust_env=False,
            headers={"Authorization": f"Bearer {GATEWAY_TOKEN}"},
        ) as client,
    ):
        await _exercise_workspace(client, mini / "workspace")
        quote = None
        if with_quote:
            seed_prior_chat(
                mini / "state" / "agents" / str(AGENT) / "agent.db",
                [
                    {
                        "id": _PRIOR,
                        "role": "assistant",
                        "content": "Earlier report.",
                        "created_at": "2026-12-13T00:00:00Z",
                    }
                ],
            )
            quote = OwnerChatQuote(
                source_item_id=f"owner-prior:{AGENT}:{_PRIOR}",
                role="assistant",
                text="Earlier report.",
            )
        await _exercise_message(client, mini / "workspace", quote=quote)
        await _exercise_image_and_resume(client, mini, quote=quote)
