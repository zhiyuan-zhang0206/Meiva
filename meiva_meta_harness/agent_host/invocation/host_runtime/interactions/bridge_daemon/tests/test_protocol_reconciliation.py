"""Exercise mid-turn inbox promotion, input-key joining and reconciliation."""

from pathlib import Path
from threading import Lock

import httpx

from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.claude.delivery import key_uuid
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    apply_events,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.tests.record_order_fixture import (
    in_order,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4

from .test_protocol import (
    SCOPE,
    NoWake,
    accept,
    assistant_projection,
    events,
    fixture,
    operation_id,
    page,
    post,
    timeline_order,
)


def _user_projection(
    text: str,
    *,
    turn_id: str,
    item_id: str,
    source: str | None = "unmatched",
    images: list[str] | None = None,
    input_key: str | None = None,
) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        follows=None,
        input_key=input_key,
        item=TimelineItem(
            item_id=item_id,
            kind="user_message",
            source=source,
            payload=text,
            images=images,
        ),
    )


def _work_projection(turn_id: str, item_id: str, text: str) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        follows=None,
        item=TimelineItem(item_id=item_id, kind="reasoning", payload=text),
    )


async def _ack_all(client: httpx.AsyncClient) -> list[int]:
    current = await page(client)
    acked: list[int] = []
    for item in current.items:
        ack = item.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json")
        ack["receipt"] = {"provider": "antigravity", "native_key": item.operation_id}
        reply = await post(client, BRIDGE_ACK, ack)
        _ = reply.raise_for_status()
        acked.append(item.inbox_id)
    return acked


def _user_items(writes: HostLocalWrites) -> list[tuple[str, str, str | None, str | None]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        found = TimelineStoreV4().read_page(conn, limit=50)
    return [
        (item.item_id, item.payload, item.source, item.meta.provider_turn_id)
        for item in found.items
        if item.kind is TimelineItemKind.USER_MESSAGE
    ]


async def _post_events_ok(client: httpx.AsyncClient, *payloads: BridgePayload) -> None:
    reply = await events(client, *payloads)
    _ = reply.raise_for_status()


async def test_mid_turn_ui_message_does_not_duplicate_after_worked_steps(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    async with client:
        prompt = _user_projection("first prompt", turn_id="main:agy:10", item_id="h10.0.0")
        step = _work_projection("main:agy:10", "h11.0.0", "step1")
        await _post_events_ok(client, BridgeStatus(status="running"), *in_order([prompt, step]))
        inbox_id = accept(writes, "op-mid", content="dispatch a worker")
        assert await _ack_all(client) == [inbox_id]
        # ACK alone does not mark the inbox completed before the provider emits USER_INPUT.
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            acked_item = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert acked_item is not None
            assert acked_item.status is TimelineItemStatus.PENDING
        # Turn 1 finishes (Worked + Assistant) before Antigravity emits USER_INPUT for User 2.
        user_proj = _user_projection(
            "dispatch a worker",
            turn_id="main:agy:20",
            item_id="h20.0.0",
            input_key=operation_id(writes, inbox_id),
        )
        record = [
            _work_projection("main:agy:10", "h12.0.0", "step2"),
            assistant_projection("main:agy:10", "h13.0.0", "turn 1 reply"),
            user_proj,
            _work_projection("main:agy:20", "h21.0.0", "step3"),
        ]
        await _post_events_ok(client, *in_order(record, after=step))
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            promoted = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert promoted is not None
            promoted_seq, promoted_rev = promoted.seq, promoted.rev
            assert promoted.status is TimelineItemStatus.COMPLETED
        # The same record row sent again neither duplicates nor promotes.
        await _post_events_ok(client, user_proj)
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            after_replay = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert after_replay is not None
            assert (after_replay.seq, after_replay.rev) == (promoted_seq, promoted_rev)
        assert _user_items(writes) == [
            ("br:" + "a" * 32 + ":h10.0.0", "first prompt", "unmatched", "main:agy:10"),
            (f"inbox:{inbox_id}", "dispatch a worker", "user", "main:agy:20"),
        ]
        br_prefix = "br:" + "a" * 32
        assert timeline_order(writes)[:6] == [
            (f"{br_prefix}:h10.0.0", "user_message"),
            (f"{br_prefix}:h11.0.0", "reasoning"),
            (f"{br_prefix}:h12.0.0", "reasoning"),
            (f"{br_prefix}:h13.0.0", "assistant_message"),
            (f"inbox:{inbox_id}", "user_message"),
            (f"{br_prefix}:h21.0.0", "reasoning"),
        ]


async def test_mid_turn_steer_promotes_between_worked_steps(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    async with client:
        prompt = _user_projection("first", turn_id="main:agy:1", item_id="h1.0.0")
        step = _work_projection("main:agy:1", "h2.0.0", "worked 1")
        await _post_events_ok(client, BridgeStatus(status="running"), *in_order([prompt, step]))
        inbox_id = accept(writes, "op-steer", content="steer now")
        assert await _ack_all(client) == [inbox_id]
        # Worked 1b arrives before provider injects the steer; Worked 2 + Assistant 1 follow it.
        record = [
            _work_projection("main:agy:1", "h3.0.0", "worked 1b"),
            _user_projection(
                "steer now",
                turn_id="main:agy:1",
                item_id="h4.0.0",
                input_key=operation_id(writes, inbox_id),
            ),
            _work_projection("main:agy:1", "h5.0.0", "worked 2"),
            assistant_projection("main:agy:1", "h6.0.0", "done"),
        ]
        await _post_events_ok(client, *in_order(record, after=step))
        br_prefix = "br:" + "a" * 32
        assert timeline_order(writes) == [
            (f"{br_prefix}:h1.0.0", "user_message"),
            (f"{br_prefix}:h2.0.0", "reasoning"),
            (f"{br_prefix}:h3.0.0", "reasoning"),
            (f"inbox:{inbox_id}", "user_message"),
            (f"{br_prefix}:h5.0.0", "reasoning"),
            (f"{br_prefix}:h6.0.0", "assistant_message"),
        ]


async def test_consecutive_mid_turn_messages_and_identical_text_preserve_all_inputs(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    async with client:
        assert (await events(client, BridgeStatus(status="running"))).status_code == 204
        first = accept(writes, "op-1", content="steer one")
        second = accept(writes, "op-2", content="steer two")
        dup_a = accept(writes, "op-dup-a", content="ok")
        dup_b = accept(writes, "op-dup-b", content="ok")
        assert await _ack_all(client) == [first, second, dup_a, dup_b]

        batch = [
            _work_projection("main:agy:1", "h2.0.0", "still working"),
            *(
                _user_projection(
                    text,
                    turn_id=f"main:agy:{turn}0",
                    item_id=f"h{turn}0.0.0",
                    input_key=operation_id(writes, inbox_id),
                )
                for turn, (inbox_id, text) in enumerate(
                    [(first, "steer one"), (second, "steer two"), (dup_a, "ok"), (dup_b, "ok")], 1
                )
            ),
        ]
        assert (await events(client, *batch)).status_code == 204
        assert _user_items(writes) == [
            (f"inbox:{first}", "steer one", "user", "main:agy:10"),
            (f"inbox:{second}", "steer two", "user", "main:agy:20"),
            (f"inbox:{dup_a}", "ok", "user", "main:agy:30"),
            (f"inbox:{dup_b}", "ok", "user", "main:agy:40"),
        ]


async def test_only_the_recorded_input_id_joins_an_inbox_row(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    async with client:
        inbox_id = accept(writes, "op-same", content="same text")
        typed = _user_projection("same text", turn_id="t1", item_id="i1")
        foreign = _user_projection("same text", turn_id="t2", item_id="i2", input_key="not-ours")
        delivered = _user_projection(
            "what the record shows",
            turn_id="t3",
            item_id="i3",
            input_key=operation_id(writes, inbox_id),
        )
        assert (await events(client, typed, foreign)).status_code == 204
        assert (await events(client, delivered)).status_code == 204
        prefix = "br:" + "a" * 32
        assert _user_items(writes) == [
            (f"{prefix}:i1", "same text", "unmatched", "t1"),
            (f"{prefix}:i2", "same text", "unmatched", "t2"),
            (f"inbox:{inbox_id}", "same text", "user", "t3"),
        ]


async def test_claude_code_records_the_uuid_derived_from_the_input_id(tmp_path: Path) -> None:
    node = HostLocalNode(
        tmp_path, tmp_path / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    (tmp_path / str(AGENT)).mkdir()
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, NoWake())
    writes.activate(AGENT)
    record_hosted(node.host_db, AGENT)
    inbox_id = accept(writes, "op-claude", content="hello")
    scope = SCOPE.model_copy(update={"provider": "claude_code"})
    recorded = _user_projection(
        "hello",
        turn_id="t1",
        item_id="i1",
        input_key=key_uuid(operation_id(writes, inbox_id)),
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, scope, [recorded])
    assert _user_items(writes) == [(f"inbox:{inbox_id}", "hello", "user", "t1")]


async def test_a_recorded_input_is_delivered_and_its_late_ack_matches(tmp_path: Path) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    async with client:
        inbox_id = accept(writes, "op-race", content="hello race\n")
        (offered,) = (await page(client)).items
        # The record shows the message before POST /bridge/v1/inbox/ack arrives.
        recorded = _user_projection(
            "hello race", turn_id="main:agy:9", item_id="h9.0.0", input_key=offered.operation_id
        )
        assert (await events(client, recorded)).status_code == 204
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            item = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert item is not None
            assert item.status is TimelineItemStatus.COMPLETED
        current = await page(client)
        assert (current.items, current.read_from_turn_id) == ([], "main:agy:9")
        ack = offered.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json")
        ack["receipt"] = {"provider": "antigravity", "native_key": offered.operation_id}
        assert (await post(client, BRIDGE_ACK, ack)).json() == {"already_acked": True}
        assert _user_items(writes) == [(f"inbox:{inbox_id}", "hello race\n", "user", "main:agy:9")]


async def test_a_pull_names_the_first_turn_the_host_holds(tmp_path: Path) -> None:
    client, _writes, _hub, _grant = fixture(tmp_path)
    async with client:
        assert (await page(client)).read_from_turn_id is None
        await _post_events_ok(
            client,
            assistant_projection("t1", "i1", "one"),
            assistant_projection("t2", "i2", "two"),
        )
        assert (await page(client)).read_from_turn_id == "t1"


async def test_updating_existing_projected_user_item_does_not_steal_later_inbox_row(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    async with client:
        # First a native message "ping" is inserted at br:...:i1.
        initial = _user_projection("ping", turn_id="t1", item_id="i1")
        assert (await events(client, initial)).status_code == 204
        # Later the user sends "ping" via Meiva UI.
        inbox_id = accept(writes, "op-ping", content="ping")
        assert await _ack_all(client) == [inbox_id]
        # Re-emitting an update for the existing native item_id must update i1, not inbox:<id>.
        updated = _user_projection(
            "ping",
            turn_id="t1",
            item_id="i1",
            source="bridge",
            input_key=operation_id(writes, inbox_id),
        )
        assert (await events(client, updated)).status_code == 204
        assert _user_items(writes) == [
            ("br:" + "a" * 32 + ":i1", "ping", "bridge", "t1"),
            (f"inbox:{inbox_id}", "ping", "user", None),
        ]


async def test_projected_peer_note_reconciles_into_its_inbox_system_note(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = fixture(tmp_path)
    async with client:
        peer = accept(writes, "op-peer", content="PR merged", origin=f"agent:{OTHER_AGENT}")
        human = accept(writes, "op-human", content="please review")
        current = await page(client)
        offered = {item.inbox_id: item.content for item in current.items}
        assert offered[peer].startswith("<system_note>\n") and offered[peer] != "PR merged"
        assert await _ack_all(client) == [peer, human]
        await _post_events_ok(
            client,
            _user_projection(
                offered[peer],
                turn_id="main:agy:1",
                item_id="h1.0.0",
                input_key=operation_id(writes, peer),
            ),
            _user_projection(
                offered[human],
                turn_id="main:agy:2",
                item_id="h2.0.0",
                input_key=operation_id(writes, human),
            ),
        )
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            items = TimelineStoreV4().read_page(conn, limit=50).items
        assert [
            (
                item.item_id,
                item.kind,
                item.note_type,
                item.source,
                item.status,
                item.meta.provider_turn_id,
                item.payload,
            )
            for item in items
        ] == [
            (
                f"inbox:{peer}",
                TimelineItemKind.SYSTEM_NOTE,
                "peer_message",
                f"agent:{OTHER_AGENT}",
                TimelineItemStatus.COMPLETED,
                "main:agy:1",
                "PR merged",
            ),
            (
                f"inbox:{human}",
                TimelineItemKind.USER_MESSAGE,
                None,
                "user",
                TimelineItemStatus.COMPLETED,
                "main:agy:2",
                "please review",
            ),
        ]
