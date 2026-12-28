from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of

# Anyone who reaches the MCP issuer's name can register a client, so the ones nobody approved yet are
# bounded. A person connects a few clients, and a failed attempt leaves one more behind; a hundred
# is far above that and still a small table.
MAX_UNAPPROVED_CLIENTS = 100
# A client asks for approval right after it registers. A day leaves room to finish later, and a
# client that is gone by then has to register again.
UNAPPROVED_CLIENT_HOURS = 24

# Approval issues a code, and a code or token row is never deleted, so a client with neither was
# never approved. One bound to an Agent was set up by the operator.
_UNAPPROVED = """
    agent_uuid IS NULL
    AND client_id NOT IN (SELECT client_id FROM mcp_oauth_codes)
    AND client_id NOT IN (SELECT client_id FROM mcp_oauth_tokens)
"""


@dataclass(frozen=True, slots=True)
class OAuthClientRecord:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]
    created_at: str
    agent_uuid: str | None = None
    wakeability: str = "pull-only"


def _decode_uris(raw: str) -> tuple[str, ...]:
    parsed = object_of(json.loads, raw)
    if not is_object_list(parsed):
        raise TypeError("expected JSON array of redirect URIs")
    uris: list[str] = []
    for item in parsed:
        if not isinstance(item, str):
            raise TypeError(f"expected string redirect URI, got {type(item).__name__}")
        uris.append(item)
    return tuple(uris)


def register_oauth_client(
    conn: sqlite3.Connection,
    *,
    client_id: str,
    client_name: str,
    redirect_uris: tuple[str, ...],
    now: str,
) -> OAuthClientRecord | None:
    """None when `MAX_UNAPPROVED_CLIENTS` already wait. Approved clients are never counted."""
    _ = conn.execute(
        f"""
        DELETE FROM mcp_oauth_clients
        WHERE julianday(created_at) <= julianday(?, ?) AND {_UNAPPROVED}
        """,  # noqa: S608 - a constant condition
        (now, f"-{UNAPPROVED_CLIENT_HOURS} hours"),
    )
    waiting = conn.execute(
        f"SELECT 1 FROM mcp_oauth_clients WHERE {_UNAPPROVED} LIMIT ?",  # noqa: S608
        (MAX_UNAPPROVED_CLIENTS,),
    ).fetchall()
    if len(waiting) >= MAX_UNAPPROVED_CLIENTS:
        return None
    uris_json = json.dumps(list(redirect_uris), separators=(",", ":"))
    _ = conn.execute(
        """
        INSERT INTO mcp_oauth_clients (client_id, client_name, redirect_uris_json, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (client_id, client_name, uris_json, now),
    )
    return OAuthClientRecord(
        client_id=client_id,
        client_name=client_name,
        redirect_uris=redirect_uris,
        created_at=now,
    )


def get_oauth_client(conn: sqlite3.Connection, client_id: str) -> OAuthClientRecord | None:
    raw = object_of(
        conn.execute(
            "SELECT client_id, client_name, redirect_uris_json, created_at, agent_uuid, wakeability "
            "FROM mcp_oauth_clients WHERE client_id = ?",
            (client_id,),
        ).fetchone
    )
    if raw is None:
        return None
    match raw:
        case (
            str() as cid,
            str() as cname,
            str() as uris_json,
            str() as created_at,
            str() | None as agent_uuid,
            str() as wakeability,
        ):
            return OAuthClientRecord(
                client_id=cid,
                client_name=cname,
                redirect_uris=_decode_uris(uris_json),
                created_at=created_at,
                agent_uuid=agent_uuid,
                wakeability=wakeability,
            )
        case _:
            raise TypeError("expected OAuth client row tuple")


def assign_client_agent(conn: sqlite3.Connection, client_id: str, agent_uuid: str) -> bool:
    result = conn.execute(
        """
        UPDATE mcp_oauth_clients SET agent_uuid = ?
        WHERE client_id = ? AND (agent_uuid IS NULL OR agent_uuid = ?)
        """,
        (agent_uuid, client_id, agent_uuid),
    )
    return result.rowcount > 0


def issue_auth_code(
    conn: sqlite3.Connection,
    *,
    code_hash: str,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    code_challenge_method: str,
    scope: str,
    expires_at: float,
) -> None:
    _ = conn.execute(
        """
        INSERT INTO mcp_oauth_codes (
            code_hash, client_id, redirect_uri, code_challenge, code_challenge_method, scope, expires_at, used
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
        """,
        (
            code_hash,
            client_id,
            redirect_uri,
            code_challenge,
            code_challenge_method,
            scope,
            expires_at,
        ),
    )


def consume_auth_code(
    conn: sqlite3.Connection,
    *,
    code_hash: str,
    client_id: str,
    redirect_uri: str,
    now_ts: float,
) -> tuple[str, str, str] | None:
    raw = object_of(
        conn.execute(
            """
            SELECT code_challenge, code_challenge_method, scope, expires_at, used
            FROM mcp_oauth_codes
            WHERE code_hash = ? AND client_id = ? AND redirect_uri = ?
            """,
            (code_hash, client_id, redirect_uri),
        ).fetchone
    )
    if raw is None:
        return None
    match raw:
        case (
            str() as challenge,
            str() as method,
            str() as scope,
            int() | float() as expires_at,
            int() as used,
        ) if not isinstance(expires_at, bool) and not isinstance(used, bool):
            if used != 0 or float(expires_at) <= now_ts:
                return None
            _ = conn.execute(
                "UPDATE mcp_oauth_codes SET used = 1 WHERE code_hash = ?", (code_hash,)
            )
            return challenge, method, scope
        case _:
            raise TypeError("expected OAuth auth code row tuple")


def store_token(
    conn: sqlite3.Connection,
    *,
    token_hash: str,
    token_kind: str,
    client_id: str,
    scope: str,
    expires_at: float,
    now: str,
) -> None:
    _ = conn.execute(
        """
        INSERT INTO mcp_oauth_tokens (
            token_hash, token_kind, client_id, scope, expires_at, revoked, created_at
        ) VALUES (?, ?, ?, ?, ?, 0, ?)
        """,
        (token_hash, token_kind, client_id, scope, expires_at, now),
    )


def verify_token(
    conn: sqlite3.Connection,
    *,
    token_hash: str,
    token_kind: str,
    now_ts: float,
) -> tuple[str, str] | None:
    raw = object_of(
        conn.execute(
            """
            SELECT client_id, scope, expires_at, revoked
            FROM mcp_oauth_tokens
            WHERE token_hash = ? AND token_kind = ?
            """,
            (token_hash, token_kind),
        ).fetchone
    )
    if raw is None:
        return None
    match raw:
        case (
            str() as client_id,
            str() as scope,
            int() | float() as expires_at,
            int() as revoked,
        ) if not isinstance(expires_at, bool) and not isinstance(revoked, bool):
            if revoked != 0 or float(expires_at) <= now_ts:
                return None
            return client_id, scope
        case _:
            raise TypeError("expected OAuth token row tuple")


def revoke_token(conn: sqlite3.Connection, *, token_hash: str) -> None:
    _ = conn.execute(
        "UPDATE mcp_oauth_tokens SET revoked = 1 WHERE token_hash = ?",
        (token_hash,),
    )
