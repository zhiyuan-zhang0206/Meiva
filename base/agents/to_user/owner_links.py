import logging
import posixpath
import re
import unicodedata
from dataclasses import dataclass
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
        "node-key",
        "node-key.hex",
        "gateway-token",
        "owner-token",
    }
)
_SAFE_DOT_DIRECTORIES = frozenset({".github", ".worktrees"})
_PROTECTED_DIRECTORIES = frozenset(
    {
        ".antigravity",
        ".aws",
        ".claude",
        ".codex",
        ".gemini",
        ".git",
        ".gnupg",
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
_SYSTEM_ROOTS = frozenset(
    {
        "bin",
        "dev",
        "etc",
        "lib",
        "lib64",
        "library",
        "proc",
        "root",
        "run",
        "sbin",
        "sys",
        "system",
        "usr",
        "var",
    }
)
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


def _system_path(target: Path) -> bool:
    parts = _key(target)
    if len(parts) < 2 or parts[1] in _SYSTEM_ROOTS:
        return True
    if parts[1] != "private":
        return False
    return parts[:3] != ("/", "private", "tmp") and parts[:4] not in {
        ("/", "private", "var", "tmp"),
        ("/", "private", "var", "folders"),
    }


@dataclass(frozen=True, slots=True)
class LinkedFilePolicy:
    user_home: Path
    protected: tuple[Path, ...]
    darwin: bool
    workspace_parents: tuple[Path, ...]
    sibling_roots: tuple[Path, ...] = ()
    sibling_workspaces: tuple[Path, ...] = ()

    def target(
        self, workspace: Path, href: str, *, legacy_alias: int | None, document: Path | None = None
    ) -> Path:
        raw = written_path(href)
        explicit = _LEGACY_WORKSPACE.search(raw)
        if explicit is not None and (
            explicit[1] == str(legacy_alias)
            or not any(_below(Path(raw), root) for root in self.sibling_roots)
        ):
            if explicit[1] != str(legacy_alias):
                raise ValueError("The link names a different Agent workspace")
            target = workspace / _workspace_name(explicit[2])
            self.require_ordinary(target, workspace)
            return target

        if raw == "~" or raw.startswith("~/"):
            located = self.user_home / raw[2:]
        elif raw.startswith("~"):
            raise ValueError("The link must use the Owner account home")
        else:
            located = (document.parent if document is not None else workspace) / raw
        target = _temporary_alias(Path(posixpath.normpath(located)), darwin=self.darwin)
        self.require_ordinary(target, workspace)
        return target

    def require_ordinary(self, target: Path, workspace: Path) -> None:
        siblings = self._matching_siblings(target)
        if any(_below(target, root) for root in self.protected) or self._outside_known_workspace(
            target, workspace, siblings
        ):
            raise ValueError("The linked file is unavailable")
        if _system_path(target) or _below(target, self.user_home / "Library"):
            raise ValueError("The linked file is unavailable")
        if any(part in _PROTECTED_DIRECTORIES or part.startswith(".env") for part in _key(target)):
            raise ValueError("The linked file is unavailable")
        parts = _visible_components(target, (workspace, *siblings))
        if len(parts) > 48 or any(not ordinary_component(part) for part in parts):
            raise ValueError("The linked file is unavailable")

    def _matching_siblings(self, target: Path) -> tuple[Path, ...]:
        explicit = tuple(root for root in self.sibling_workspaces if _below(target, root))
        numbered = tuple(
            root / target.parts[len(root.parts)]
            for root in self.sibling_roots
            if _below(target, root)
            and len(target.parts) > len(root.parts) + 1
            and re.fullmatch(r"[1-9][0-9]{0,18}", target.parts[len(root.parts)])
        )
        return explicit + numbered

    def _outside_known_workspace(
        self, target: Path, workspace: Path, siblings: tuple[Path, ...]
    ) -> bool:
        return (
            any(_below(target, folder) for folder in self.workspace_parents)
            and not _below(target, workspace)
            and not siblings
        )


def ordinary_component(value: str) -> bool:
    part = unicodedata.normalize("NFC", value).casefold()
    return (
        bool(part)
        and (not part.startswith(".") or part in _SAFE_DOT_DIRECTORIES)
        and part not in _CREDENTIAL_NAMES
        and not part.endswith(_CREDENTIAL_SUFFIXES)
        and "\\" not in part
        and part.isprintable()
    )


def _visible_components(target: Path, known_roots: tuple[Path, ...]) -> tuple[str, ...]:
    parts = _key(target)
    for root in known_roots:
        if _below(target, root):
            return parts[len(root.parts) :]
    return parts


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
