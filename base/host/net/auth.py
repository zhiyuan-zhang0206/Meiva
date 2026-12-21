"""Cluster bearer auth and session cookie helpers.

The cluster API authenticates every bearer as an HTTP `Authorization: Bearer <token>`
header: an accepting side may compare the token in constant time (`verify_bearer`) or
keep only SHA-256 digests and verify against those (`verify_bearer_digest`).
`new_session_id` mints an opaque browser session token from the caller's generator and
`session_cookie_header` builds its Set-Cookie header.

Pure stdlib so this foundational module stays importable without host configuration.
The browser HTTP transport owns its session records and revocation
(`meiva_meta_harness.browser_http.session`).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import random
import re
import stat
from base64 import urlsafe_b64encode
from collections.abc import Collection
from pathlib import Path

from base.host.net import (
    ClusterSecretMissingError as ClusterSecretMissingError,
)
from base.host.net import (
    bearer_header as bearer_header,
)
from base.host.net import (
    require_cluster_secret as require_cluster_secret,
)

_SCHEME = "Bearer "
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~-]{32,256}")
_MAX_TOKEN_BYTES = 1024
_COOKIE_NAME = "meiva_session"
_DEFAULT_SESSION_TTL_SECONDS = 24 * 3600


def read_token_file(path: Path, *, uid: int | None = None) -> str:
    """Read a private `meiva.token` file strictly without following symlinks."""
    if not path.is_absolute():
        raise ValueError(f"meiva.token path must be absolute: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise ValueError(f"meiva.token file does not exist: {path}") from None
    except OSError as exc:
        raise ValueError(f"meiva.token file cannot be opened safely: {path}: {exc}") from None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise ValueError(f"meiva.token file must be private to its owner: {path}")
            if uid is not None and info.st_uid != uid:
                raise ValueError(f"meiva.token file must be owned by the host user: {path}")
            raw = handle.read(_MAX_TOKEN_BYTES + 1)
    except OSError as exc:
        raise ValueError(f"meiva.token file cannot be read: {path}: {exc}") from None
    if len(raw) > _MAX_TOKEN_BYTES:
        raise ValueError(f"meiva.token file is too large: {path}")
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise ValueError(f"meiva.token file must be ASCII text: {path}") from None
    if _TOKEN_RE.fullmatch(token) is None:
        raise ValueError("meiva.token must be 32 to 256 URL-safe characters")
    return token


def verify_bearer(authorization: str | None, secret: str) -> bool:
    """True iff `authorization` carries exactly `Bearer <secret>`, compared in
    constant time. A blank configured `secret` never verifies — an unset
    cluster secret fails closed (rejects every caller) rather than open.
    """
    if not secret or not authorization or not authorization.startswith(_SCHEME):
        return False
    presented = authorization[len(_SCHEME) :]
    return hmac.compare_digest(presented, secret)


def verify_bearer_digest(authorization: str | None, digests: Collection[str]) -> bool:
    """True iff `authorization` carries `Bearer <token>` whose SHA-256 hex is one
    of `digests`, each compared in constant time. The accepting side keeps only
    digests, never tokens; blank digests never verify."""
    if not authorization or not authorization.startswith(_SCHEME):
        return False
    presented = hashlib.sha256(authorization[len(_SCHEME) :].encode()).hexdigest()
    matched = False
    for digest in digests:
        matched |= bool(digest) and hmac.compare_digest(presented, digest)
    return matched


# meiva:note
# The one session identifier: 256 bits drawn from the caller's generator and encoded URL-safe. The
# identifier is a bearer secret, so the generator is a required argument and a caller hands in the
# process's system generator (`secrets.SystemRandom`; `OsRandom` in the CLI). The parameter is typed
# `random.Random` because the gateway's configuration carries that type while its value is a system
# generator -- nothing here mints a second source of its own.
def new_session_id(rng: random.Random) -> str:
    """Return an opaque URL-safe identifier with 256 bits of entropy."""
    return urlsafe_b64encode(rng.randbytes(32)).rstrip(b"=").decode("ascii")


def session_cookie_header(
    token: str,
    *,
    secure: bool = False,
    ttl_seconds: int = _DEFAULT_SESSION_TTL_SECONDS,
) -> dict[str, str]:
    """Build a Set-Cookie header value for the session cookie.

    Args:
        token: an opaque server-side session identifier.
        secure: the gateway's effective cookie policy; if True, add ``Secure``.
        ttl_seconds: browser persistence lifetime in seconds.
    """
    # Without Max-Age Chromium treats this as a session cookie and drops it on
    # restart, forcing a re-login even while the server-side row is valid.
    flags = f"HttpOnly; SameSite=Lax; Path=/; Max-Age={ttl_seconds}"
    if secure:
        flags += "; Secure"
    return {"Set-Cookie": f"{_COOKIE_NAME}={token}; {flags}"}
