from dataclasses import dataclass

SNAPSHOT_TIMEOUT_S = 1.5


@dataclass(frozen=True, slots=True)
class PeerRead[Snapshot]:
    replies: dict[str, Snapshot]
    unavailable_hosts: tuple[str, ...]
