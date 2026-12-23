from __future__ import annotations

_SCHEME = "Bearer "


def bearer_header(secret: str) -> dict[str, str]:
    return {"Authorization": f"{_SCHEME}{secret}"}
