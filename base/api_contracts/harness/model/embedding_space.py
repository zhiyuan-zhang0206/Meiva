"""Provider-free identity of the memory embedding space (Gemini Embedding 2)."""

from dataclasses import dataclass

GEMINI_NAME = "gemini"
GEMINI_MODEL_ID = "gemini-embedding-2"
GEMINI_DIM = 3072
GEMINI_FINGERPRINT = f"{GEMINI_NAME}:{GEMINI_MODEL_ID}:dim={GEMINI_DIM}"


@dataclass(frozen=True)
class EmbeddingDescriptor:
    name: str
    dim: int
    fingerprint: str


GEMINI_DESCRIPTOR = EmbeddingDescriptor(GEMINI_NAME, GEMINI_DIM, GEMINI_FINGERPRINT)


def get_descriptor(name: str = GEMINI_NAME) -> EmbeddingDescriptor:
    if name == GEMINI_NAME:
        return GEMINI_DESCRIPTOR
    raise ValueError(f"unknown embedding provider {name!r} (known: {GEMINI_NAME})")
