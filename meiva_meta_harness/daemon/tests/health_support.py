import hashlib
from pathlib import Path

from base.native_process.loaded_commit import LoadedCommit

__all__ = ["token_digest", "unknown_image"]


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def unknown_image() -> LoadedCommit:
    return LoadedCommit(Path(__file__).resolve().parents[3], None)
