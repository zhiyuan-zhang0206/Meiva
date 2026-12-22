"""Refuse a new Agent whose model needs a provider credential its machine does not hold."""

from __future__ import annotations


class MissingModelCredentialError(ValueError):
    """Names the credential, never a value; the creator reads this text."""

    def __init__(self, credential: str, *, model: str, node: str) -> None:
        super().__init__(
            f"Machine {node} has no {credential}, which model {model} needs. Add it to that "
            "machine's credentials file, or choose another model or machine."
        )
