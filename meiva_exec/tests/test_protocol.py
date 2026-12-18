import json

import pytest

from meiva_exec.protocol import (
    Cancel,
    Exited,
    Frame,
    FrameError,
    Harness,
    HarnessGone,
    KilledBy,
    Output,
    Refuse,
    Release,
    Run,
    Spawned,
    StartError,
    StartErrorKind,
    decode,
    encode,
)

_FRAMES: list[Frame] = [
    Run("u1", "/run/req.json", "/run/res.json", "/work", {"PATH": "/bin"}, 30.0),
    Cancel("u1"),
    Output("u1", "hello \u00e9\n"),
    Exited("u1", 0, KilledBy.NONE),
    Exited("u1", None, KilledBy.EXEC_LOST),
    Exited(
        "u1",
        None,
        KilledBy.NONE,
        start_error=StartError(StartErrorKind.EDITABLE_INSTALL_POISONED, "bad", ("a.pth",)),
    ),
    Harness("agent-1"),
    HarnessGone("agent-1"),
    Spawned("agent-1", "u1", 4242),
    Release("u1"),
    Refuse("u1"),
]


@pytest.mark.parametrize("frame", _FRAMES)
def test_every_frame_survives_its_line(frame: Frame) -> None:
    line = encode(frame)

    assert line.endswith(b"\n")
    assert line.count(b"\n") == 1
    assert decode(line.rstrip(b"\n")) == frame


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "launch", "argv": ["sh"]},
        {"type": "cancel"},
        {"type": "cancel", "unit_id": "u1", "argv": ["sh"]},
        {"type": "exited", "unit_id": "u1", "returncode": 0, "killed_by": "oom"},
        {"type": "spawned", "agent": "a", "unit_id": "u1", "pid": True},
        {
            "type": "run",
            "unit_id": "u1",
            "request_path": "/q",
            "result_path": "/r",
            "cwd": "/",
            "env": {"A": 1},
            "timeout_s": 3,
        },
        {
            "type": "run",
            "unit_id": "u1",
            "request_path": "/q",
            "result_path": "/r",
            "cwd": "/",
            "env": {},
            "timeout_s": 0,
        },
    ],
)
def test_an_unknown_or_malformed_frame_is_refused(raw: dict[str, object]) -> None:
    with pytest.raises(FrameError):
        _ = decode(json.dumps(raw).encode())


def test_a_line_that_is_not_an_object_is_refused() -> None:
    with pytest.raises(FrameError):
        _ = decode(b"[1, 2]")
    with pytest.raises(FrameError):
        _ = decode(b"\xff")
