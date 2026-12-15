from pathlib import Path
from uuid import UUID

import pytest

from base.agents.incarnation.prior_messages import (
    PriorChatCursorStaleError,
    PriorChatPageUnavailableError,
    install_prior_chat_schema,
    read_latest_prior_reply,
    read_prior_chat_page,
)
from base.db.sqlite.write import read_transaction, write_transaction

_AGENT = UUID("0190a000-0000-7ae5-874e-57999af9eaa6")
_OTHER = UUID("0190a000-0000-7900-89d9-b545721fd52e")
_TWO_MIB = 2 << 20


def _write_messages(database: Path, contents: list[str]) -> None:
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        install_prior_chat_schema(conn)
        _ = conn.executemany(
            "INSERT INTO owner_prior_chat_messages "
            "(agent, generation, position, id, role, content, created_at) "
            "VALUES (?, 0, ?, ?, 'user', ?, '2026-12-13T00:00:00Z')",
            [
                (str(_AGENT), position, f"{position:064x}", content)
                for position, content in enumerate(contents, start=1)
            ],
        )


def test_prior_page_byte_limit_keeps_the_remaining_rows_reachable(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _write_messages(database, ["x", "é" * (_TWO_MIB // 2)])
    with read_transaction(database, timeout_s=5.0) as conn:
        newest = read_prior_chat_page(conn, _AGENT, 0, "latest")
        assert [row["id"] for row in newest["prior_messages"]] == [f"{2:064x}"]
        cursor = newest["next_before_prior_id"]
        assert cursor is not None
        older = read_prior_chat_page(conn, _AGENT, 0, cursor)
        assert [row["id"] for row in older["prior_messages"]] == [f"{1:064x}"]
        assert older["next_before_prior_id"] is None

    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE owner_prior_chat_messages SET content = content || 'x' WHERE position = 2"
        )
    with (
        read_transaction(database, timeout_s=5.0) as conn,
        pytest.raises(PriorChatPageUnavailableError, match="exceeds the page limit"),
    ):
        _ = read_prior_chat_page(conn, _AGENT, 0, "latest")


def test_prior_cursor_is_bound_to_the_scope_and_page_boundary(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _write_messages(database, ["synthetic message"] * 65)
    with read_transaction(database, timeout_s=5.0) as conn:
        cursor = read_prior_chat_page(conn, _AGENT, 0, "latest")["next_before_prior_id"]
        assert cursor is not None
        with pytest.raises(PriorChatCursorStaleError):
            _ = read_prior_chat_page(conn, _OTHER, 0, cursor)
        with pytest.raises(PriorChatCursorStaleError):
            _ = read_prior_chat_page(conn, _AGENT, 1, cursor)

    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE owner_prior_chat_messages SET id = ? WHERE position = 2", (f"{66:064x}",)
        )
    with (
        read_transaction(database, timeout_s=5.0) as conn,
        pytest.raises(PriorChatCursorStaleError, match="page boundary"),
    ):
        _ = read_prior_chat_page(conn, _AGENT, 0, cursor)


def test_latest_prior_reply_preserves_position_and_skips_user_mail(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _write_messages(database, ["previous user", "restored output", "latest question"])
    with write_transaction(database, darwin=False, timeout_s=5.0) as conn:
        _ = conn.execute(
            "UPDATE owner_prior_chat_messages SET role = 'assistant' WHERE position = 2"
        )
    with read_transaction(database, timeout_s=5.0) as conn:
        assert read_latest_prior_reply(conn, _AGENT, 0) == "restored output"
        assert read_latest_prior_reply(conn, _OTHER, 0) is None
