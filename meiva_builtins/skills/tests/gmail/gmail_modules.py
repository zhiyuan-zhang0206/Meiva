# meiva:note
# The modules of the gmail skill, loaded the way the skill scripts are loaded: by file path,
# each registered in `sys.modules` under the bare name its siblings import it by
# (`gmail_auth`, `imap`, ...), dependencies first; the CLI entry is `gmail_feed`. A test therefore holds the very objects the
# skill holds, and the error and plan classes it builds are the ones the skill raises and
# matches on. Every call loads a fresh set, so a test module keeps the set it loaded.

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from email.message import EmailMessage, Message
from pathlib import Path
from types import ModuleType
from typing import Protocol, TextIO, TypedDict, cast

from meiva_builtins.skills.tests.skill_script import load_skill_script


class GmailAuthor(TypedDict):
    id: str | None
    name: str | None


class GmailAttachment(TypedDict):
    filename: str
    content_type: str
    disposition: str | None
    size: int
    path: str


class GmailPost(TypedDict):
    platform: str
    message_id: str
    list_id: str | None
    url: str | None
    title: str | None
    text: str
    author: GmailAuthor
    published_at: str | None
    list_unsubscribe: str | None
    attachments: list[GmailAttachment]
    fetched_at: str
    fetched_via: str


class GmailS1Media(TypedDict):
    kind: str
    path: str


class GmailS1Item(TypedDict):
    platform: str
    source_id: str
    url: str | None
    author: GmailAuthor
    matrix_entity: str | None
    title: str | None
    text: str | None
    transcript: str | None
    published_at: str | None
    fetched_at: str | None
    fetched_via: str | None
    media: list[GmailS1Media]
    stats: dict[str, object]
    raw_path: str


class AuthSources(Protocol):
    password_file: Path


class _AuthSourcesFactory(Protocol):
    def __call__(
        self,
        *,
        account_env: str,
        password_file: Path,
        security_cmd: str,
        keychain_timeout_s: float,
    ) -> AuthSources: ...


class AuthModule(Protocol):
    AuthSources: _AuthSourcesFactory
    GmailError: type[Exception]

    def account_from_keychain_dump(self, dump: str) -> str: ...


class HeadersModule(Protocol):
    def parse_list_id(self, raw: str | None) -> str | None: ...
    def iso(self, date_hdr: str | None) -> str | None: ...
    def meta(self, msg: Message[str, str]) -> dict[str, str | None]: ...
    def addr_list(self, raw: str | None) -> list[str]: ...
    def _html_to_text(self, html_body: str) -> str: ...
    def body_text(self, msg: EmailMessage) -> str: ...


class WireModule(Protocol):
    def xgm(self, query: str) -> str: ...
    def parse_search_response(
        self, typ: str, data: Sequence[bytes | None], query: str
    ) -> list[bytes]: ...
    def recent(self, ids: list[bytes], n: int | None) -> list[bytes]: ...
    def parse_drafts_folder(self, lines: Sequence[object]) -> str: ...


class QueriesModule(Protocol):
    def since_to_ts(self, since: str | None, now_ts: int) -> int | None: ...
    def read_query(self, query: str | None, message_id: str | None) -> str: ...
    def discover_query(self, since_ts: int | None) -> str: ...


class ReplyPlan(Protocol):
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    in_reply_to: str | None
    references: str | None


class ForwardPlan(Protocol):
    subject: str
    body: str


class ComposeModule(Protocol):
    def message_id(self, account: str, token: str) -> str: ...
    def plan_reply(
        self, orig: EmailMessage, message_id: str, account: str, reply_all: bool
    ) -> ReplyPlan: ...
    def plan_forward(self, orig: EmailMessage, note: str) -> ForwardPlan: ...


class ImapModule(Protocol):
    def keychain_read(self, auth: AuthSources, *extra: str) -> str: ...
    def app_password(self, auth: AuthSources) -> str: ...
    def save(self, post: GmailPost, raw_eml: bytes, *, root: Path) -> Path: ...
    def to_s1(
        self, post: GmailPost, *, root: Path, matrix_entity: str | None = None
    ) -> GmailS1Item: ...
    def _post_from_mirror(self, raw: object, path: Path) -> GmailPost: ...


class FeedProcess(Protocol):
    pass


class _FeedProcessFactory(Protocol):
    def __call__(
        self,
        *,
        auth: AuthSources,
        mirror_root: Path,
        now_ts: int,
        message_id_local: str,
    ) -> FeedProcess: ...


class FeedModule(Protocol):
    Process: _FeedProcessFactory

    def body_arg(self, body: str | None, piped_body: str) -> str: ...
    def main(self, argv: Sequence[str], proc: FeedProcess, stdin: TextIO) -> None: ...


@dataclass(frozen=True)
class GmailModules:
    auth: AuthModule
    headers: HeadersModule
    wire: WireModule
    queries: QueriesModule
    compose: ComposeModule
    imap: ImapModule
    smtp: ModuleType
    feed: FeedModule


def _load(stem: str, name: str) -> ModuleType:
    return load_skill_script("integrations", "gmail", "scripts", f"{stem}.py", name=name)


def load_gmail_modules() -> GmailModules:
    return GmailModules(
        auth=cast("AuthModule", _load("gmail_auth", "gmail_auth")),
        headers=cast("HeadersModule", _load("gmail_headers", "gmail_headers")),
        wire=cast("WireModule", _load("gmail_wire", "gmail_wire")),
        queries=cast("QueriesModule", _load("gmail_queries", "gmail_queries")),
        compose=cast("ComposeModule", _load("gmail_compose", "gmail_compose")),
        imap=cast("ImapModule", _load("imap", "imap")),
        smtp=_load("smtp", "smtp"),
        feed=cast("FeedModule", _load("feed", "gmail_feed")),
    )
