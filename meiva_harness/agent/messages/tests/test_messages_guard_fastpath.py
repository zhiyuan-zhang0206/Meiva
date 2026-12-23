import types
from collections.abc import Callable, Sequence

import pytest
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    AnyMessage,
    HumanMessage,
    MessageLikeRepresentation,
    RemoveMessage,
)
from langgraph.graph.message import REMOVE_ALL_MESSAGES

from meiva_harness.agent.messages.guard import (
    MessagesMutationError,
    guarded_add_messages,
    guarded_delta_reducer,
)
from meiva_harness.messages import guard

StateBuilder = Callable[[], tuple[Sequence[object], Sequence[object]]]


def _msgs(*specs: tuple[str, str]) -> list[AnyMessage]:
    return [HumanMessage(content=c, id=i) for i, c in specs]


def _ids(messages: list[AnyMessage]) -> list[str | None]:
    return [m.id for m in messages]


def _dump(messages: list[AnyMessage]) -> list[dict[str, object]]:
    return [m.model_dump() for m in messages]


def _builder_id(build: object) -> str:
    assert isinstance(build, types.FunctionType)
    return build.__name__


def _fast_path_disabled(*_args: object, **_kwargs: object) -> None:
    pass


def _fold(build: StateBuilder, *, fast: bool) -> list[AnyMessage]:
    if fast:
        return guarded_delta_reducer(*build())
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(guard, "_try_pure_append", _fast_path_disabled)
        return guarded_delta_reducer(*build())


def _append_batch() -> tuple[list[AnyMessage], Sequence[object]]:
    return _msgs(("b0", "zero")), [
        [HumanMessage(content="n0", id="n0"), AIMessage(content="n1", id="n1")]
    ]


def _append_duplicate_ids_in_one_write() -> tuple[list[AnyMessage], Sequence[object]]:
    return _msgs(("b0", "zero")), [
        [HumanMessage(content="v1", id="dup"), HumanMessage(content="v2", id="dup")]
    ]


def _append_then_modify_last_then_append() -> tuple[list[AnyMessage], Sequence[object]]:
    return _msgs(("b0", "zero"), ("b1", "one")), [
        [HumanMessage(content="n0", id="n0")],
        [HumanMessage(content="n0-fixed", id="n0")],
        [HumanMessage(content="n1", id="n1")],
    ]


def _wipe_then_append() -> tuple[list[AnyMessage], Sequence[object]]:
    base = _msgs(("b0", "zero"), ("b1", "one"))
    return base, [
        [
            RemoveMessage(id=REMOVE_ALL_MESSAGES),
            base[0],
            HumanMessage(content="r0", id="r0"),
        ],
        [HumanMessage(content="n0", id="n0")],
    ]


def _delta_form_current_then_append() -> tuple[Sequence[object], Sequence[object]]:
    base = _msgs(("b0", "zero"), ("b1", "one"))
    delta_current: list[object] = [RemoveMessage(id="b1"), *base]
    return delta_current, [[HumanMessage(content="n0", id="n0")]]


def _chunk_write() -> tuple[list[AnyMessage], Sequence[object]]:
    return _msgs(("b0", "zero")), [[AIMessageChunk(content="chunk", id="ck0")]]


_ACCEPT_BUILDERS = [
    _append_batch,
    _append_duplicate_ids_in_one_write,
    _append_then_modify_last_then_append,
    _wipe_then_append,
    _delta_form_current_then_append,
    _chunk_write,
]


@pytest.mark.parametrize("build", _ACCEPT_BUILDERS, ids=_builder_id)
def test_fold_result_matches_slow_path(build: StateBuilder) -> None:
    fast = _fold(build, fast=True)
    slow = _fold(build, fast=False)
    assert _dump(fast) == _dump(slow)
    assert _ids(fast) == _ids(slow)


def _edit_middle_message() -> tuple[list[AnyMessage], Sequence[object]]:
    base = _msgs(("b0", "zero"), ("b1", "one"), ("b2", "two"))
    return base, [[HumanMessage(content="CHANGED", id="b1")]]


def _targeted_removal() -> tuple[list[AnyMessage], Sequence[object]]:
    base = _msgs(("b0", "zero"), ("b1", "one"), ("b2", "two"))
    return base, [[RemoveMessage(id="b0")]]


@pytest.mark.parametrize(
    "build",
    [
        _edit_middle_message,
        _targeted_removal,
    ],
    ids=_builder_id,
)
def test_violations_raise_with_and_without_fast_path(build: StateBuilder) -> None:
    with pytest.raises(MessagesMutationError):
        _fold(build, fast=True)
    with pytest.raises(MessagesMutationError):
        _fold(build, fast=False)


def test_fast_append_keeps_survivor_identity_and_never_mutates_the_base() -> None:
    base = _msgs(("b0", "zero"), ("b1", "one"))
    n0 = HumanMessage(content="n0", id="n0")
    folded = guarded_delta_reducer(base, [[n0]])
    assert _ids(base) == ["b0", "b1"]
    assert folded is not base
    assert folded[0] is base[0] and folded[1] is base[1]
    assert folded[2] is n0


def test_missing_ids_stay_on_the_slow_path() -> None:
    def build() -> tuple[list[AnyMessage], Sequence[object]]:
        return _msgs(("b0", "zero")), [
            [HumanMessage(content="anonymous")],
            [HumanMessage(content="n0", id="n0")],
        ]

    fast = _fold(build, fast=True)
    slow = _fold(build, fast=False)
    assert [type(m).__name__ for m in fast] == [type(m).__name__ for m in slow]
    assert [m.content for m in fast] == ["zero", "anonymous", "n0"]
    assert _ids(fast)[0] == _ids(slow)[0] == "b0"
    assert _ids(fast)[2] == _ids(slow)[2] == "n0"
    assert fast[1].id is not None and slow[1].id is not None


def test_unknown_id_removal_declines_fast_path_and_matches_add_messages() -> None:
    def hold() -> list[MessageLikeRepresentation]:
        return [RemoveMessage(id="not-present")]

    with pytest.raises(ValueError, match="ID that doesn't exist"):
        guarded_delta_reducer(_msgs(("b0", "zero")), [hold()])
    with pytest.raises(ValueError, match="ID that doesn't exist"):
        guarded_add_messages(_msgs(("b0", "zero")), hold())
    with pytest.raises(ValueError, match="ID that doesn't exist"):
        guard.add_messages(list[MessageLikeRepresentation](_msgs(("b0", "zero"))), hold())
