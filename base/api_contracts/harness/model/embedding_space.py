"""Provider-free identity of the supported memory embedding spaces."""

import hashlib
import json
import re
from dataclasses import dataclass

GEMINI_NAME = "gemini"
GEMINI_MODEL_ID = "gemini-embedding-2"
GEMINI_DIM = 3072
GEMINI_FINGERPRINT = f"{GEMINI_NAME}:{GEMINI_MODEL_ID}:dim={GEMINI_DIM}"

GEMMA_NAME = "embeddinggemma"
GEMMA_DIM = 768
QUERY_PREFIX = "task: search result | query: "
DOCUMENT_PREFIX = "title: none | text: "
INSERT_SPECIAL_TOKENS = True


def fingerprint_for_revision(revision: str | None) -> str:
    # meiva:note
    # Identify a user-pinned artifact and this exact retrieval protocol.
    if revision is None or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision) is None:
        raise ValueError(
            "the embedding revision must pin a lowercase 40-hex checkpoint commit "
            "or 64-hex artifact SHA256"
        )
    protocol = (
        revision,
        GEMMA_DIM,
        QUERY_PREFIX,
        DOCUMENT_PREFIX,
        INSERT_SPECIAL_TOKENS,
        "l2-normalized-float32",
    )
    return hashlib.sha256(json.dumps(protocol).encode()).hexdigest()


@dataclass(frozen=True)
class EmbeddingDescriptor:
    name: str
    dim: int
    fingerprint: str


def get_descriptor(name: str, *, revision: str | None = None) -> EmbeddingDescriptor:
    if name == GEMINI_NAME:
        return EmbeddingDescriptor(name, GEMINI_DIM, GEMINI_FINGERPRINT)
    if name == GEMMA_NAME:
        return EmbeddingDescriptor(name, GEMMA_DIM, fingerprint_for_revision(revision))
    raise ValueError(f"unknown embedding provider {name!r} (known: {GEMMA_NAME}, {GEMINI_NAME})")
