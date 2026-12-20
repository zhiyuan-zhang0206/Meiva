from collections.abc import Mapping
from typing import Final

MIN_SQLITE_VERSION: Final = (3, 51, 3)

_WAL: Final = "wal"
_SYNCHRONOUS_FULL: Final = 2


class WriteConnectionRejectedError(RuntimeError): ...


def verify_sqlite_version(linked: tuple[int, int, int]) -> None:
    if linked < MIN_SQLITE_VERSION:
        floor = ".".join(map(str, MIN_SQLITE_VERSION))
        actual = ".".join(map(str, linked))
        raise WriteConnectionRejectedError(f"linked SQLite {actual} is older than {floor}")


def required_pragmas(*, darwin: bool) -> Mapping[str, str | int]:
    required: dict[str, str | int] = {"journal_mode": _WAL, "synchronous": _SYNCHRONOUS_FULL}
    if darwin:
        required["fullfsync"] = 1
        required["checkpoint_fullfsync"] = 1
    return required


def verify_write_connection(readback: Mapping[str, object], *, darwin: bool) -> None:
    mismatches = [
        f"{name}={readback.get(name)!r} (need {want!r})"
        for name, want in required_pragmas(darwin=darwin).items()
        if str(readback.get(name)).lower() != str(want).lower()
    ]
    if mismatches:
        raise WriteConnectionRejectedError("write connection rejected: " + ", ".join(mismatches))
