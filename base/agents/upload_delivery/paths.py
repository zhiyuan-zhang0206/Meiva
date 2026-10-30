# meiva:note
# Shared helpers for agent file uploads. An upload moves through two directories, and the
# difference is the point:
#
# - the staging directory (`<MEIVA_HOME>/uploads/<agent_id>`, overridable) is where the gateway
#   writes the raw bytes it received and serves them back from;
# - the delivered directory (`<MEIVA_HOME>/workspaces/<agent_id>/<name>`) is on the machine that
#   runs the agent, inside that agent's own workspace — the place the agent can read.
#
# The staging root is the same on every gateway; the delivered root is the target machine's own
# home (`UnitIdentity.home`), so a copy that crosses machines lands in the receiver's workspace,
# not in a directory on the sender. Silent native-image uploads
# (`/api/agents/N/uploads/<name>`) stay in staging: the claim node fetches them over HTTP instead
# of reading the gateway's disk, so they have no delivered copy.
#
# Three call sites must agree on the mapping: the gateway upload endpoint (writes and serves), the
# gateway message endpoint (validates a referenced image is this agent's), and the claim node
# (fetches an upload to inline it). Centralizing the path <-> url mapping keeps those three in
# lockstep.

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from base.agents.messages.inbound_images import image_mime_for
from base.paths import workspace_path
from base.paths.private_dir import ensure_private_dir


class UploadResponse(Protocol):
    @property
    def content(self) -> bytes: ...

    def raise_for_status(self) -> object: ...


class UploadClient(Protocol):
    def get(self, url: str, *, timeout: float) -> UploadResponse: ...


def agent_upload_dir(agent_id: int, *, root: Path, create: bool = True) -> Path:
    directory = root / str(agent_id)
    return ensure_private_dir(directory) if create else directory


# meiva:note
# The delivered copy lives in the agent's own workspace, derived from the home of the
# machine that runs it (`UnitIdentity.home`), never from the sender's. `workspace_path` is
# the pure derivation there; this function only adds the per-cluster directory name the
# upload owner is configured with.
def delivered_upload_dir(agent_id: int, *, home: Path, name: str, create: bool = True) -> Path:
    directory = workspace_path(home, agent_id) / name
    return ensure_private_dir(directory) if create else directory


def sanitize_upload_name(filename: str) -> str:
    """Strip directory separators from an uploaded filename (no traversal on write)."""
    return filename.replace("/", "_").replace("\\", "_")


# meiva:note
# A display filename is text, never a path: `source.complete` echoes it verbatim into
# the system message that announces a delivered batch, one `- name: path` line per
# object. A control character there would let the name forge another line, so the
# character class is owned once, here, and enforced twice: at the intake boundary
# (a 422 the caller can act on) and in `Object.filename` (the record itself, which
# also covers replay of a stored manifest) — an earlier task.
# meiva:link base/agents/upload_delivery/docs/storage.meiva.okf.md
CONTROL_CHARACTERS = r"\x00-\x1f\x7f"
FILENAME_PATTERN = rf"^[^{CONTROL_CHARACTERS}]+$"


def has_control_characters(name: str) -> bool:
    return re.search(rf"[{CONTROL_CHARACTERS}]", name) is not None


def upload_url(agent_id: int, name: str) -> str:
    """The HTTP path an uploaded file is addressed by."""
    return f"/api/agents/{agent_id}/uploads/{name}"


# meiva:note
# Traversal-safe resolution of an upload name inside one directory: a name that escapes it
# (`..`, an absolute path, a separator that survived) raises `ValueError`, so a crafted url or
# filename cannot reach an arbitrary file.
def resolve_upload_path(directory: Path, name: str) -> Path:
    base = directory.resolve()
    target = (base / name).resolve()
    if target == base or not target.is_relative_to(base):
        raise ValueError(f"upload name {name!r} escapes the upload directory {base}")
    return target


def fetch_upload_b64(
    agent_id: int, name: str, *, client: Callable[[], UploadClient]
) -> tuple[str, str]:
    """Fetch an uploaded image from the gateway over HTTP and return
    (mime_type, base64_ascii).

    The upload physically lives on the gateway (the frontend's single entry
    point writes it there); its address is the `/api/agents/<id>/uploads/<name>`
    URL. Fetching that URL is the one uniform path for every agent — a remote
    runner's claim node must not read the gateway's local disk (the same-host
    assumption class as the inspector's local session probe). The fetch carries
    the cluster-secret bearer, same as every other agent -> gateway dial.

    Raises:
        ValueError: `name` is not a recognized image type.
        OSError: the upload is gone or the gateway is unreachable (the claim
            node degrades the image block to a text note on this).
    """
    mime = image_mime_for(name)
    if mime is None:
        raise ValueError(f"upload {name!r} is not a recognized image type")
    import httpx

    url = f"/api/agents/{agent_id}/uploads/{name}"
    try:
        resp = client().get(url, timeout=15.0)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise OSError(f"fetch upload {url!r} failed: {exc}") from exc
    return mime, base64.standard_b64encode(resp.content).decode("ascii")


# ── upload limits (audit round-2 security P1-2) ─────────────────────────────
# The upload endpoint is the gateway's one authenticated user->disk write
# surface. Without caps it is an unlimited write-to-disk DoS (any caller with
# a session/Bearer can fill the disk) and its serve-back path can hand a
# browser a rendered HTML/SVG payload (stored XSS). These constants bound the
# write; `serve_upload` headers bound the serve-back. Deliberately constants,
# not config: a limit that can be tuned away per-cluster is a limit that
# silently disappears; operators who need more change the constant.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # per file — read-into-memory + disk cap
MAX_AGENT_UPLOAD_BYTES = 500 * 1024 * 1024  # total per agent (quota)
MAX_AGENT_UPLOAD_FILES = 1000  # file count per agent (inode-ish bound)

# Suffixes whose content executes in a browser when served inline (direct
# navigation / iframe). Served with Content-Disposition: attachment +
# X-Content-Type-Options: nosniff instead of refused, so a legitimate upload
# (an HTML mockup an agent is asked to analyze) still works — the agent reads
# files itself and is unaffected by how the browser would render them.
_RENDERABLE_SUFFIXES = frozenset({".html", ".htm", ".svg", ".xhtml", ".xml", ".md"})


def render_safe_headers(name: str) -> dict[str, str]:
    """Extra response headers for serving an upload back. Renderable types get
    attachment + nosniff so a stored payload cannot execute in a browser;
    everything else gets nosniff alone (belt and suspenders — a content-type
    mismatch is then inert)."""
    headers = {"X-Content-Type-Options": "nosniff"}
    if Path(name).suffix.lower() in _RENDERABLE_SUFFIXES:
        headers["Content-Disposition"] = f'attachment; filename="{Path(name).name}"'
    return headers
