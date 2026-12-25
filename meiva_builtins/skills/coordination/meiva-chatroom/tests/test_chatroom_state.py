from __future__ import annotations

from typing import Protocol, cast

import pytest

from meiva_builtins.skills.tests.skill_script import load_skill_script


class _Entry(Protocol):
    seq: int
    body: str


class _Wake(Protocol):
    target: str
    entries: tuple[_Entry, ...]


class _RoomState(Protocol):
    seq: int
    cursors: dict[str, int]


class _PostRequest(Protocol):
    pass


class _PostRequestFactory(Protocol):
    def __call__(
        self,
        *,
        sender: str,
        label: str | None,
        mentions: tuple[str, ...],
        mention_all: bool,
        body: str,
        ts: str,
        caller: str | None,
    ) -> _PostRequest: ...


class _StateModule(Protocol):
    PostRequest: _PostRequestFactory

    def new_state(
        self,
        *,
        title: str,
        host_agent: str,
        host_machine: str,
        host_label: str,
        members: dict[str, str],
    ) -> _RoomState: ...

    def with_member(
        self, state: _RoomState, agent_id: str, label: str, *, from_start: bool
    ) -> _RoomState: ...

    def plan_post(
        self, state: _RoomState, request: _PostRequest
    ) -> tuple[_RoomState, _Entry, tuple[_Wake, ...]]: ...

    def with_acks(self, state: _RoomState, acks: dict[str, int]) -> _RoomState: ...


class _RenderModule(Protocol):
    def render_entry(self, entry: _Entry) -> str: ...


class _SerialModule(Protocol):
    def dump_state(self, state: _RoomState) -> str: ...
    def load_state(self, text: str) -> _RoomState: ...


class _FenceModule(Protocol):
    def close_open_fence(self, body: str) -> str: ...


class _ChatroomModules(Protocol):
    state: _StateModule
    render: _RenderModule
    serial: _SerialModule
    fence: _FenceModule


class _ChatroomLoader(Protocol):
    def load_chatroom_modules(self) -> _ChatroomModules: ...


M = cast(
    _ChatroomLoader,
    load_skill_script("coordination", "meiva-chatroom", "tests", "chatroom_modules.py"),
).load_chatroom_modules()
cs = M.state
cr = M.render
ss = M.serial
fence = M.fence
TS = "2026-11-25 13:45"


def _room() -> _RoomState:
    return cs.new_state(
        title="exampleproj",
        host_agent="00000000-0000-7000-8000-000000006942",
        host_machine="ubuntu",
        host_label="Host",
        members={
            "00000000-0000-7000-8000-000000000101": "Claude",
            "00000000-0000-7000-8000-000000000102": "GPT",
            "00000000-0000-7000-8000-000000000103": "Gemini",
        },
    )


def _post(
    state: _RoomState,
    sender: str,
    *mentions: str,
    all_: bool = False,
    body: str = "hi",
    caller: str | None = None,
) -> tuple[_RoomState, _Entry, tuple[_Wake, ...]]:
    request = cs.PostRequest(
        sender=sender,
        label=None,
        mentions=tuple(mentions),
        mention_all=all_,
        body=body,
        ts=TS,
        caller=caller,
    )
    return cs.plan_post(state, request)


def test_seq_is_monotonic_and_wakes_only_the_mentioned() -> None:
    state, first, wakes = _post(
        _room(), "00000000-0000-7000-8000-000000000101", "00000000-0000-7000-8000-000000000103"
    )
    assert (state.seq, first.seq) == (1, 1)
    assert [w.target for w in wakes] == ["00000000-0000-7000-8000-000000000103"]
    state, second, _ = _post(
        state, "00000000-0000-7000-8000-000000000103", "00000000-0000-7000-8000-000000000101"
    )
    assert second.seq == 2


def test_sender_is_never_woken_even_when_mentioned_or_mention_all() -> None:
    _, _, wakes = _post(
        _room(),
        "00000000-0000-7000-8000-000000000101",
        "00000000-0000-7000-8000-000000000101",
        "00000000-0000-7000-8000-000000000102",
    )
    assert [w.target for w in wakes] == ["00000000-0000-7000-8000-000000000102"]
    _, _, wakes = _post(_room(), "00000000-0000-7000-8000-000000000101", all_=True)
    assert [w.target for w in wakes] == [
        "00000000-0000-7000-8000-000000006942",
        "00000000-0000-7000-8000-000000000102",
        "00000000-0000-7000-8000-000000000103",
    ]


def test_delta_covers_everything_since_the_targets_cursor_across_rounds() -> None:
    state, _, _ = _post(
        _room(),
        "00000000-0000-7000-8000-000000000101",
        "00000000-0000-7000-8000-000000000102",
        body="one",
    )
    state, _, _ = _post(
        state,
        "00000000-0000-7000-8000-000000000102",
        "00000000-0000-7000-8000-000000000101",
        body="two",
    )
    state, _, wakes = _post(
        state,
        "00000000-0000-7000-8000-000000000101",
        "00000000-0000-7000-8000-000000000103",
        body="three",
    )
    gemini = wakes[0]
    assert [e.seq for e in gemini.entries] == [1, 2, 3]
    assert state.cursors["00000000-0000-7000-8000-000000000103"] == 0
    state = cs.with_acks(state, {"00000000-0000-7000-8000-000000000103": 3})
    state, _, wakes = _post(
        state,
        "00000000-0000-7000-8000-000000000101",
        "00000000-0000-7000-8000-000000000103",
        "00000000-0000-7000-8000-000000000102",
        body="four",
    )
    by_target = {w.target: [e.seq for e in w.entries] for w in wakes}
    assert by_target == {
        "00000000-0000-7000-8000-000000000103": [4],
        "00000000-0000-7000-8000-000000000102": [3, 4],
    }


def test_a_new_member_cursor_starts_at_the_present() -> None:
    cursor = 2
    from_start = False
    state, _, _ = _post(
        _room(), "00000000-0000-7000-8000-000000000101", "00000000-0000-7000-8000-000000000102"
    )
    state, _, _ = _post(
        state, "00000000-0000-7000-8000-000000000102", "00000000-0000-7000-8000-000000000101"
    )
    state = cs.with_member(
        state, "00000000-0000-7000-8000-000000009000", "Late", from_start=from_start
    )
    assert state.cursors["00000000-0000-7000-8000-000000009000"] == cursor
    _, _, wakes = _post(
        state, "00000000-0000-7000-8000-000000000101", "00000000-0000-7000-8000-000000009000"
    )
    assert [e.seq for e in wakes[0].entries] == list(range(cursor + 1, 4))


def test_invalid_posts_fail_fast() -> None:
    state = _room()
    with pytest.raises(ValueError, match="not a member"):
        _post(state, "00000000-0000-7000-8000-000000007777", "00000000-0000-7000-8000-000000000101")
    with pytest.raises(ValueError, match="not members"):
        _post(state, "00000000-0000-7000-8000-000000000101", "00000000-0000-7000-8000-000000007777")
    with pytest.raises(ValueError, match="non-empty"):
        _post(
            state,
            "00000000-0000-7000-8000-000000000101",
            "00000000-0000-7000-8000-000000000102",
            body="  \n",
        )
    with pytest.raises(ValueError, match="not a member"):
        _post(state, "someone", "00000000-0000-7000-8000-000000000102")
    with pytest.raises(ValueError, match="already a member"):
        cs.with_member(state, "00000000-0000-7000-8000-000000000101", "again", from_start=False)


def test_state_round_trips_through_json() -> None:
    state, _, _ = _post(
        _room(),
        "00000000-0000-7000-8000-000000000101",
        "00000000-0000-7000-8000-000000000102",
        body="line one\n\nline *two*",
    )
    assert ss.load_state(ss.dump_state(state)) == state


def test_wake_targets_keep_their_cursor_until_acknowledged() -> None:
    state, _, wakes = _post(
        _room(),
        "00000000-0000-7000-8000-000000000101",
        "00000000-0000-7000-8000-000000000102",
        "00000000-0000-7000-8000-000000000103",
    )
    assert state.cursors == {
        "00000000-0000-7000-8000-000000006942": 0,
        "00000000-0000-7000-8000-000000000101": 1,
        "00000000-0000-7000-8000-000000000102": 0,
        "00000000-0000-7000-8000-000000000103": 0,
    }
    state = cs.with_acks(state, {"00000000-0000-7000-8000-000000000102": 1})
    assert (
        state.cursors["00000000-0000-7000-8000-000000000102"] == 1
        and state.cursors["00000000-0000-7000-8000-000000000103"] == 0
    )
    assert (
        cs.with_acks(state, {"00000000-0000-7000-8000-000000000102": 0}).cursors[
            "00000000-0000-7000-8000-000000000102"
        ]
        == 1
    )
    _, _, again = _post(
        state,
        "00000000-0000-7000-8000-000000000101",
        "00000000-0000-7000-8000-000000000102",
        "00000000-0000-7000-8000-000000000103",
        body="two",
    )
    assert {w.target: [e.seq for e in w.entries] for w in again} == {
        "00000000-0000-7000-8000-000000000102": [2],
        "00000000-0000-7000-8000-000000000103": [1, 2],
    }
    assert len(wakes) == 2


def test_acks_reject_strangers_and_the_future() -> None:
    state, _, _ = _post(
        _room(), "00000000-0000-7000-8000-000000000101", "00000000-0000-7000-8000-000000000102"
    )
    with pytest.raises(ValueError, match="not members"):
        cs.with_acks(state, {"00000000-0000-7000-8000-000000007777": 1})
    with pytest.raises(ValueError, match="beyond"):
        cs.with_acks(state, {"00000000-0000-7000-8000-000000000102": 2})


def test_a_post_with_an_unclosed_fence_cannot_swallow_the_next_entry() -> None:
    state, first, _ = _post(
        _room(),
        "00000000-0000-7000-8000-000000000101",
        "00000000-0000-7000-8000-000000000102",
        body="look:\n```python\nx = 1",
    )
    _, second, _ = _post(
        state,
        "00000000-0000-7000-8000-000000000102",
        "00000000-0000-7000-8000-000000000101",
        body="reply",
    )
    assert first.body == "look:\n```python\nx = 1\n```"
    assert fence.close_open_fence(first.body) == first.body
    text = cr.render_entry(first) + cr.render_entry(second)
    assert text.index("\n```\n") < text.index("### #002")
