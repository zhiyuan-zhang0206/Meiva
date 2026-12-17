from __future__ import annotations

import asyncio
from contextlib import AbstractContextManager
from sqlite3 import Connection

from services.agent_runner.external_mcp import OAuthClientInfo

from ...host_db import ExternalAgentStore


class HostOAuthMixin:
    __slots__ = ()
    store: ExternalAgentStore

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...

    def register_client(
        self, client_id: str, client_name: str, redirect_uris: tuple[str, ...], now: str
    ) -> OAuthClientInfo:
        with self.open_db() as conn:
            rec = self.store.register_oauth_client(
                conn,
                client_id=client_id,
                client_name=client_name,
                redirect_uris=redirect_uris,
                now=now,
            )
            return OAuthClientInfo(rec.client_id, rec.client_name, rec.redirect_uris)

    def get_client(self, client_id: str) -> OAuthClientInfo | None:
        with self.open_db(read_only=True) as conn:
            rec = self.store.get_oauth_client(conn, client_id)
            return (
                None
                if rec is None
                else OAuthClientInfo(rec.client_id, rec.client_name, rec.redirect_uris)
            )

    def issue_auth_code(
        self,
        *,
        code_hash: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str,
        expires_at: float,
    ) -> None:
        with self.open_db() as conn:
            self.store.issue_auth_code(
                conn,
                code_hash=code_hash,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                scope=scope,
                expires_at=expires_at,
            )

    def consume_auth_code(
        self, *, code_hash: str, client_id: str, redirect_uri: str, now_ts: float
    ) -> tuple[str, str, str] | None:
        with self.open_db() as conn:
            return self.store.consume_auth_code(
                conn,
                code_hash=code_hash,
                client_id=client_id,
                redirect_uri=redirect_uri,
                now_ts=now_ts,
            )

    def store_token(
        self,
        *,
        token_hash: str,
        token_kind: str,
        client_id: str,
        scope: str,
        expires_at: float,
        now: str,
    ) -> None:
        with self.open_db() as conn:
            self.store.store_token(
                conn,
                token_hash=token_hash,
                token_kind=token_kind,
                client_id=client_id,
                scope=scope,
                expires_at=expires_at,
                now=now,
            )

    def verify_token(
        self, *, token_hash: str, token_kind: str, now_ts: float
    ) -> tuple[str, str] | None:
        with self.open_db(read_only=True) as conn:
            return self.store.verify_token(
                conn, token_hash=token_hash, token_kind=token_kind, now_ts=now_ts
            )

    def revoke_token(self, *, token_hash: str) -> None:
        with self.open_db() as conn:
            self.store.revoke_token(conn, token_hash=token_hash)

    def _resolve_principal_sync(self, principal: str) -> str | None:
        with self.open_db(read_only=True) as conn:
            uid = self.store.get_principal_identity(conn, principal)
            return None if uid is None or self.store.get_by_uuid(conn, uid) is None else uid

    def _resolve_client_name_sync(self, client_name: str) -> str | None:
        with self.open_db(read_only=True) as conn:
            rec = self.store.get_by_client_name(conn, client_name)
            return None if rec is None else rec.uuid

    async def resolve_principal_identity(self, principal: str) -> str | None:
        return await asyncio.to_thread(self._resolve_principal_sync, principal)

    async def resolve_client_name_identity(self, client_name: str) -> str | None:
        return await asyncio.to_thread(self._resolve_client_name_sync, client_name)


def assert_oauth_principal_claim(
    store: ExternalAgentStore, conn: Connection, *, principal: str | None, client_name: str
) -> None:
    if not principal or not principal.startswith("oauth:"):
        return
    bound_uuid = store.get_principal_identity(conn, principal)
    if bound_uuid is None:
        return
    existing_target = store.get_by_client_name(conn, client_name)
    if existing_target is None or existing_target.uuid != bound_uuid:
        raise ValueError("OAuth principal is already bound to a different external agent identity")
