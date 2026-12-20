# meiva:link docs/history/2026-12-12/manual-unread-read-state.md

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from base.host.boundary.untyped import object_of


@dataclass(frozen=True, slots=True)
class PublicationReadState:
    seen_seq: int
    manual_unread_revision: int | None


@dataclass(frozen=True, slots=True)
class AdvanceSeen:
    up_to_seq: int


@dataclass(frozen=True, slots=True)
class MarkManualUnread:
    pass


@dataclass(frozen=True, slots=True)
class ClearManualUnread:
    observed_revision: int


type ReadStateCommand = AdvanceSeen | MarkManualUnread | ClearManualUnread
type LatestDeliverySeq = Callable[[sqlite3.Connection], int]


def initialize_read_state(conn: sqlite3.Connection) -> None:
    _ = conn.execute(
        """
        CREATE TABLE IF NOT EXISTS publication_read_state (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            seen_seq INTEGER NOT NULL CHECK (seen_seq >= 0),
            manual_generation INTEGER NOT NULL DEFAULT 0 CHECK (manual_generation >= 0),
            manual_unread INTEGER NOT NULL DEFAULT 0 CHECK (
                manual_unread = 0 OR (manual_unread = 1 AND manual_generation > 0)
            )
        ) STRICT
        """
    )


def read_state(conn: sqlite3.Connection) -> PublicationReadState:
    row = conn.execute(
        "SELECT seen_seq, CASE WHEN manual_unread = 1 THEN manual_generation END "
        "FROM publication_read_state WHERE singleton = 1"
    )
    match object_of(row.fetchone):
        case None:
            return PublicationReadState(0, None)
        case (int() as seen_seq, (int() | None) as revision):
            return PublicationReadState(seen_seq, revision)
        case _:
            raise TypeError("invalid publication read state row")


def apply_read_state(
    conn: sqlite3.Connection,
    command: ReadStateCommand,
    *,
    latest_delivery_seq: LatestDeliverySeq,
) -> None:
    if not conn.in_transaction:
        raise RuntimeError("read state requires an authorized host transaction")
    match command:
        case AdvanceSeen(up_to_seq):
            if not 0 < up_to_seq <= latest_delivery_seq(conn):
                raise ValueError("seen position must be within the agent's newest delivery")
            _ = conn.execute(
                "INSERT INTO publication_read_state (singleton, seen_seq) VALUES (1, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET seen_seq = excluded.seen_seq "
                "WHERE publication_read_state.seen_seq < excluded.seen_seq",
                (up_to_seq,),
            )
        case MarkManualUnread():
            _ = conn.execute(
                "INSERT INTO publication_read_state (singleton, seen_seq, manual_generation, manual_unread) "
                "VALUES (1, 0, 1, 1) ON CONFLICT(singleton) DO UPDATE SET "
                "manual_generation = publication_read_state.manual_generation + 1, manual_unread = 1"
            )
        case ClearManualUnread(observed_revision):
            _ = conn.execute(
                "UPDATE publication_read_state SET manual_unread = 0 "
                "WHERE singleton = 1 AND manual_unread = 1 AND manual_generation = ?",
                (observed_revision,),
            )
