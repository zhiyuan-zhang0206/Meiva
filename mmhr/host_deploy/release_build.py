"""The reserved immutable OCI release-mode stub."""

from __future__ import annotations

from dataclasses import dataclass

OCI_RELEASE_NOT_IMPLEMENTED = "immutable Docker OCI image releases are not implemented yet"


@dataclass(frozen=True, slots=True)
class ImmutableOciRelease:
    """Reserved immutable Docker OCI release mode: the image is the release.

    No release-build or activation call site supports this mode yet; selecting it fails loudly
    instead of exposing speculative operations.
    """

    def __post_init__(self) -> None:
        raise NotImplementedError(OCI_RELEASE_NOT_IMPLEMENTED)


__all__ = ["OCI_RELEASE_NOT_IMPLEMENTED", "ImmutableOciRelease"]
