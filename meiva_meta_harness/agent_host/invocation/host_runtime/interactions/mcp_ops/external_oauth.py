from __future__ import annotations

from contextlib import AbstractContextManager
from sqlite3 import Connection

from meiva_meta_harness.browser_http.external_mcp import OAuthClientInfo, Wakeability

from ...host_db import oauth_store


class HostOAuthMixin:
    __slots__ = ()

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[Connection]: ...

    def register_client(
        self, client_id: str, client_name: str, redirect_uris: tuple[str, ...], now: str
    ) -> OAuthClientInfo | None:
        with self.open_db() as conn:
            rec = oauth_store.register_oauth_client(
                conn,
                client_id=client_id,
                client_name=client_name,
                redirect_uris=redirect_uris,
                now=now,
            )
            if rec is None:
                return None
            return OAuthClientInfo(rec.client_id, rec.client_name, rec.redirect_uris)

    def get_client(self, client_id: str) -> OAuthClientInfo | None:
        with self.open_db(read_only=True) as conn:
            rec = oauth_store.get_oauth_client(conn, client_id)
            return (
                None
                if rec is None
                else OAuthClientInfo(
                    rec.client_id,
                    rec.client_name,
                    rec.redirect_uris,
                    rec.agent_uuid,
                    Wakeability(rec.wakeability),
                )
            )

    def assign_client_agent(self, client_id: str, agent_uuid: str) -> bool:
        with self.open_db() as conn:
            return oauth_store.assign_client_agent(conn, client_id, agent_uuid)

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
            oauth_store.issue_auth_code(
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
            return oauth_store.consume_auth_code(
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
            oauth_store.store_token(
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
            return oauth_store.verify_token(
                conn, token_hash=token_hash, token_kind=token_kind, now_ts=now_ts
            )

    def revoke_token(self, *, token_hash: str) -> None:
        with self.open_db() as conn:
            oauth_store.revoke_token(conn, token_hash=token_hash)
