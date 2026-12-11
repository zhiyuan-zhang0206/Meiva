import asyncio
from collections.abc import Iterable, Mapping

from base.cluster.machines import list_paused
from base.db import Database


def machine_scope(labels: Mapping[str, str]) -> str | None:
    if any(
        labels.get(key) not in (None, "", "0", "-") for key in ("agent_id", "attributes_agent_id")
    ):
        return None
    return labels.get("attributes_machine") or labels.get("machine") or labels.get("machine_name")


async def paused_alert_machines(
    db: Database, labels: Iterable[Mapping[str, str]]
) -> frozenset[str]:
    if not any(machine_scope(item) for item in labels):
        return frozenset()
    return frozenset(name for name, _ in await asyncio.to_thread(list_paused, db))
