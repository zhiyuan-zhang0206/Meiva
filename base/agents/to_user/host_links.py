import logging
import posixpath
import re
import unicodedata
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from urllib.parse import unquote, urlsplit

from base.agents.to_user.resources import markdown_links

_log = logging.getLogger(__name__)
_LINK_BODY_BYTES = 2 << 20
_LEGACY_WORKSPACE = re.compile(r"(?:^|/)\.meiva/workspaces/([1-9][0-9]{0,18})/(.+)$")
_CREDENTIAL_NAMES = frozenset(
    {
        "authorized_keys",
        "credentials",
        "credentials.json",
        ".credentials.json",
        "known_hosts",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_rsa",
        "passwd",
        "shadow",
        "keychain",
        "keychains",
        "agent.db",
        "owner.json",
        "node.json",
        "host.json",
        "node-key",
        "node-key.hex",
        "node-token",
        "gateway-token",
        "owner-token",
        ".git-credentials",
        ".netrc",
        ".npmrc",
        ".pypirc",
    }
)
_SAFE_DOT_DIRECTORIES = frozenset({".github", ".worktrees"})
_PROTECTED_DIRECTORIES = frozenset(
    {
        ".antigravity",
        ".aws",
        ".azure",
        ".claude",
        ".docker",
        ".gemini",
        ".git",
        ".gnupg",
        ".kube",
        ".ssh",
    }
)
_CREDENTIAL_SUFFIXES = (
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".jks",
    ".kdbx",
    ".keychain",
    ".keychain-db",
)
_PROTECTED_SYSTEM_PATHS = tuple(
    Path(path)
    for path in (
        "/dev",
        "/proc",
        "/run",
        "/sys",
        "/System/Volumes/Data",
        "/etc/ssh",
        "/etc/ssl/private",
        "/private/etc/ssh",
        "/private/etc/ssl/private",
        "/private/var/db",
        "/private/var/run",
        "/var/db",
        "/var/run",
    )
)
_CREDENTIAL_CONFIGS = frozenset({"gh", "gcloud", "op", "1password"})
_CODEX_PRIVATE = frozenset(
    {
        "archived_sessions",
        "auth.json",
        "config.toml",
        "history.jsonl",
        "log",
        "session_index.jsonl",
        "sessions",
    }
)
_MEIVA_PRIVATE = frozenset({"db-authority", "run", "secrets", "state"})
_MAC_TEMP = (
    ("/tmp", "/private/tmp"),  # noqa: S108 - a namespace alias, not a temporary-file creation
    ("/var/tmp", "/private/var/tmp"),  # noqa: S108 - a namespace alias
    ("/var/folders", "/private/var/folders"),
)


def written_path(href: str) -> str:
    uri = urlsplit(href)
    if uri.scheme not in ("", "file") or uri.query or uri.netloc.lower() not in ("", "localhost"):
        raise ValueError("Only local file links can be opened")
    if href.startswith("//") or (uri.scheme == "file" and not href.lower().startswith("file://")):
        raise ValueError("Only local file links can be opened")
    name = unquote(uri.path, errors="strict")
    if not name or not name.isprintable() or "\\" in name or name.startswith("//"):
        raise ValueError("The file link has an invalid path")
    return name


def _key(path: Path) -> tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)


def _below(path: Path, root: Path) -> bool:
    parts = _key(root)
    return _key(path)[: len(parts)] == parts


def _temporary_alias(target: Path, *, darwin: bool) -> Path:
    if darwin:
        for old, new in _MAC_TEMP:
            if target.is_relative_to(old):
                return Path(new) / target.relative_to(old)
    return target


@dataclass(frozen=True, slots=True)
class LinkedFilePolicy:
    user_home: Path
    protected: tuple[Path, ...]
    darwin: bool

    def target(
        self, workspace: Path, href: str, *, legacy_alias: int | None, document: Path | None = None
    ) -> Path:
        raw = written_path(href)
        explicit = _LEGACY_WORKSPACE.search(raw)
        if explicit is not None and explicit[1] == str(legacy_alias):
            target = workspace / _workspace_name(explicit[2])
            self.require_ordinary(target)
            return target

        if raw == "~" or raw.startswith("~/"):
            located = self.user_home / raw[2:]
        elif raw.startswith("~"):
            raise ValueError("The link must use the Owner account home")
        else:
            located = (document.parent if document is not None else workspace) / raw
        target = _temporary_alias(Path(posixpath.normpath(located)), darwin=self.darwin)
        self.require_ordinary(target)
        return target

    def require_ordinary(self, target: Path) -> None:
        if target.anchor != "/" or not _ordinary_path(_key(target)[1:]):
            raise ValueError("The linked file is unavailable")
        if any(_below(target, root) for root in (*self.protected, *_PROTECTED_SYSTEM_PATHS)):
            raise ValueError("The linked file is unavailable")

    def resolved_target(self, target: Path) -> Path:
        self.require_ordinary(target)
        try:
            resolved = target.resolve(strict=True)
        except RuntimeError as exc:
            raise ValueError("The file has an invalid symbolic link") from exc
        self.require_ordinary(resolved)
        return resolved


def ordinary_component(value: str) -> bool:
    part = unicodedata.normalize("NFC", value).casefold()
    return _ordinary_component(part) and (not part.startswith(".") or part in _SAFE_DOT_DIRECTORIES)


def _ordinary_component(part: str) -> bool:
    return (
        bool(part)
        and part not in (".", "..")
        and part not in _CREDENTIAL_NAMES
        and part not in _PROTECTED_DIRECTORIES
        and not part.startswith((".env", ".meiva-upload-"))
        and not part.endswith(_CREDENTIAL_SUFFIXES)
        and "\\" not in part
        and part.isprintable()
    )


def _ordinary_path(parts: tuple[str, ...]) -> bool:
    if not all(_ordinary_component(part) for part in parts):
        return False
    return all(
        (
            parent != ".codex"
            or (
                child not in _CODEX_PRIVATE
                and not child.endswith((".sqlite", ".sqlite-shm", ".sqlite-wal"))
            )
        )
        and (parent != ".config" or child not in _CREDENTIAL_CONFIGS)
        and (parent != ".meiva" or child not in _MEIVA_PRIVATE)
        for parent, child in pairwise((*parts, ""))
    )


def _workspace_name(relative: str) -> Path:
    clean = Path(posixpath.normpath(relative))
    if clean.is_absolute() or clean == Path() or ".." in clean.parts:
        raise ValueError("The link leaves its explicit Agent workspace")
    return clean


def verify_link_target(
    policy: LinkedFilePolicy,
    workspace: Path,
    href: str,
    markdown: str,
    *,
    legacy_alias: int | None,
    document: Path | None = None,
) -> Path:
    if len(markdown.encode()) > _LINK_BODY_BYTES:
        raise ValueError("The source message has no available file links")
    target = policy.target(workspace, href, legacy_alias=legacy_alias, document=document)
    for published in markdown_links(markdown):
        try:
            verified = policy.target(
                workspace, published, legacy_alias=legacy_alias, document=document
            )
        except ValueError:
            _log.debug("Skipping an unavailable published file link")
            continue
        if target == verified:
            return target
    raise ValueError("The source message does not publish this file link")
