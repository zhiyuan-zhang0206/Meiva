from dataclasses import dataclass
from sqlite3 import Connection

from base.host.boundary.untyped import object_of

from .evidence import HandoffError, HandoffOffer


@dataclass(frozen=True, slots=True)
class HandoffIntent:
    generation: int
    operation_key: str
    target: str
    offer: HandoffOffer | None


def install_journal(conn: Connection) -> None:
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS handoff_intent (
            generation INTEGER PRIMARY KEY REFERENCES placement_link(generation),
            operation_key TEXT NOT NULL UNIQUE,
            target TEXT NOT NULL,
            offer BLOB
        ) STRICT
    """)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS handoff_received (
            generation INTEGER PRIMARY KEY REFERENCES placement_link(generation),
            offer_digest TEXT NOT NULL
        ) STRICT
    """)


def record_intent(conn: Connection, *, generation: int, operation_key: str, target: str) -> None:
    _ = conn.execute(
        "INSERT INTO handoff_intent (generation, operation_key, target) VALUES (?, ?, ?)",
        (generation, operation_key, target),
    )


def read_intent(conn: Connection, operation_key: str) -> HandoffIntent | None:
    row = conn.execute(
        "SELECT generation, operation_key, target, offer FROM handoff_intent WHERE operation_key=?",
        (operation_key,),
    )
    match object_of(row.fetchone):
        case None:
            return None
        case (
            int() as generation,
            str() as key,
            str() as target,
            (bytes() | None) as offer,
        ):
            return HandoffIntent(
                generation, key, target, HandoffOffer.model_validate_json(offer) if offer else None
            )
        case _:
            raise HandoffError("malformed durable handoff intent")


def require_intent(conn: Connection, operation_key: str) -> HandoffIntent:
    intent = read_intent(conn, operation_key)
    if intent is None:
        raise HandoffError("handoff does not match a durable freeze")
    return intent


def read_outbound_offer(conn: Connection, generation: int) -> HandoffOffer | None:
    row = conn.execute("SELECT offer FROM handoff_intent WHERE generation=?", (generation,))
    match object_of(row.fetchone):
        case (bytes() as offer,):
            return HandoffOffer.model_validate_json(offer)
        case None | (None,):
            return None
        case _:
            raise HandoffError("malformed durable handoff offer")


def record_offer(conn: Connection, offer: HandoffOffer) -> None:
    _ = conn.execute(
        "UPDATE handoff_intent SET offer=? WHERE operation_key=?",
        (offer.model_dump_json().encode(), offer.cut.operation_key),
    )


def has_offer(conn: Connection, offer: HandoffOffer) -> bool:
    row = conn.execute(
        "SELECT offer_digest FROM handoff_received WHERE generation=?", (offer.cut.generation,)
    )
    match object_of(row.fetchone):
        case None:
            return False
        case (str() as digest,) if digest == offer.digest():
            return True
        case _:
            raise HandoffError("target already staged another offer for this generation")


def record_received(conn: Connection, offer: HandoffOffer) -> None:
    _ = conn.execute(
        "INSERT INTO handoff_received (generation, offer_digest) VALUES (?, ?)",
        (offer.cut.generation, offer.digest()),
    )
