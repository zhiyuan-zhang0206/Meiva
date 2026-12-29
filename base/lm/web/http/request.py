"""The parts of a provider HTTP request before URL encoding."""

from dataclasses import dataclass


# meiva:note
# One request as its parts, before any encoding: the endpoint, the query parameters appended
# after `?`, a `suffix` that is percent-quoted and appended to the endpoint (the page URL of a
# Jina read), headers in order, an optional body and the method.
@dataclass(frozen=True)
class HttpRequest:
    url: str
    query: tuple[tuple[str, str], ...]
    suffix: str
    headers: tuple[tuple[str, str], ...]
    data: bytes | None
    method: str
