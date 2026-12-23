"""`python -m meiva_meta_harness.deploy_tools.usage_backfill`, once per Host after its update.

It reads, and prints three independent findings. Each has its own switch, and only a switch writes:

- `--add-missing`: calls in the CLIs' records that no ledger has, at the time they were made.
- `--drop-duplicates`: calls that several Agents' ledgers have. The Agent with a turn in the call's
  session keeps the row. Without exactly one such Agent, nothing is dropped.
- `--fill-prices`: rows that never had a price and whose model has one. Costs already there stay.

The first two read only the calls of external CLIs. `skipped_rows` counts the other rows by what
their ids start with.

Before each write it puts a copy of the database and an `undo.sql` into
`<home>/backups/usage-ledger/<time>-<switch>/<agent>/`; `sqlite3 agent.db < undo.sql` gives the
ledger rows back as they were. The report has the size of these copies, and the command refuses to
write unless twice that size is free. The Host can keep running: every write is one short transaction, and a
call has one row however often it is booked. A second run finds nothing left to do.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from shutil import disk_usage
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.api_contracts.runtime_locators import RecordHarness
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_price_book
from base.paths.home import user_home as resolve_user_home
from base.paths.host_home import host_home
from meiva_meta_harness.agent_host.invocation.provider.recorded_calls import RecordHome
from meiva_meta_harness.agent_host.invocation.provider.usage_record import HostUsageRow
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import call_key
from meiva_meta_harness.agent_host.invocation.settlement.usage_backfill import (
    booked_calls,
    missing_usage,
    session_of,
    skipped_rows,
    turn_sessions,
    unpriced_usage,
)
from meiva_meta_harness.agent_host.invocation.settlement.usage_rows import upsert_usage_rows
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from meiva_meta_harness.storage.schemas.host import HOST_DB

type Switch = Literal["add-missing", "drop-duplicates", "fill-prices"]

_TIMEOUT_S = 30.0

# One ledger row as the SQL that writes it back. `quote` keeps every digit of a REAL.
_ROW_SQL = """
SELECT 'INSERT OR REPLACE INTO host_llm_usage_ledger (call_id, turn_inbox_id, occurred_at, '
    || 'billing_mode, model, calls, tokens_in, tokens_out, tokens_reasoning, cache_read, '
    || 'cache_write_5m, cache_write_1h, cache_write_30m, cost_usd, priced) VALUES ('
    || concat_ws(', ', quote(call_id), quote(turn_inbox_id), quote(occurred_at),
        quote(billing_mode), quote(model), quote(calls), quote(tokens_in), quote(tokens_out),
        quote(tokens_reasoning), quote(cache_read), quote(cache_write_5m), quote(cache_write_1h),
        quote(cache_write_30m), quote(cost_usd), quote(priced))
    || ');'
FROM host_llm_usage_ledger WHERE call_id = ?
"""
_ABSENT_SQL = "SELECT 'DELETE FROM host_llm_usage_ledger WHERE call_id = ' || quote(?) || ';'"


class _Args(argparse.Namespace):
    home: Path
    add_missing: bool
    drop_duplicates: bool
    fill_prices: bool


def record_homes(user_home: Path) -> Mapping[RecordHarness, RecordHome]:
    return {
        "claude_code": RecordHome("claude_code", user_home / ".claude"),
        "codex": RecordHome("codex", user_home / ".codex"),
        "antigravity": RecordHome("antigravity", user_home),
    }


def hosted_agents(conn: Connection) -> dict[UUID, str | None]:
    """The Agents this Host runs, each with its model: an Antigravity row can lack one."""
    agents: dict[UUID, str | None] = {}
    for row in object_sequence(
        conn.execute(
            "SELECT agent_uuid, json_extract(entry_json, '$.model') FROM host_agent_registry "
            "WHERE kind <> 'route' ORDER BY agent_uuid"
        ).fetchall()
    ):
        match row:
            case (str() as agent, (str() | None) as model):
                agents[UUID(agent)] = model
            case _:
                raise ValueError("Malformed Agent model")
    return agents


def _undo_sql(conn: Connection, call_ids: Iterable[str]) -> str:
    lines: list[str] = []
    for call_id in call_ids:
        row = object_of(conn.execute(_ROW_SQL, (call_id,)).fetchone) or object_of(
            conn.execute(_ABSENT_SQL, (call_id,)).fetchone
        )
        match row:
            case (str() as line,):
                lines.append(line)
            case _:
                raise ValueError("Malformed usage ledger row")
    return "\n".join(("BEGIN IMMEDIATE;", *lines, "COMMIT;", ""))


@dataclass(frozen=True, slots=True)
class Ledgers:
    """The agent databases of one Host, and where copies of them go before a write."""

    home: Path
    now: datetime

    def database(self, agent: UUID) -> Path:
        return self.home / "state" / "agents" / str(agent) / "agent.db"

    def backup_bytes(self, agents: Iterable[UUID]) -> int:
        total = 0
        for agent in agents:
            with AGENT_DB.read(self.database(agent), timeout_s=_TIMEOUT_S) as conn:
                match object_of(
                    conn.execute(
                        "SELECT page_count * page_size FROM pragma_page_count, pragma_page_size"
                    ).fetchone
                ):
                    case (int() as size,):
                        total += size
                    case _:
                        raise ValueError("Malformed database size")
        return total

    def change(
        self, switch: str, agent: UUID, call_ids: Sequence[str], apply: Callable[[Connection], int]
    ) -> int:
        database = self.database(agent)
        backups = self.home / "backups" / "usage-ledger"
        folder = backups / f"{self.now:%Y%m%dT%H%M%S%fZ}-{switch}" / str(agent)
        folder.mkdir(mode=0o700, parents=True)
        copy, undo = folder / "agent.db", folder / "undo.sql"
        for path in (copy, undo):
            path.touch(mode=0o600)
        with AGENT_DB.read(database, timeout_s=_TIMEOUT_S) as conn:
            # SQLite reads the pages itself, those still in the write-ahead log included.
            _ = copy.write_bytes(conn.serialize())
        with AGENT_DB.write(
            database, darwin=sys.platform == "darwin", timeout_s=_TIMEOUT_S
        ) as conn:
            _ = undo.write_text(_undo_sql(conn, call_ids), encoding="utf-8")
            return apply(conn)


@dataclass(slots=True)
class _Total:
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float | None = None
    # A call of these models costs something that nobody has published.
    no_price: dict[str, dict[str, int]] = field(default_factory=dict)

    def add(self, row: HostUsageRow) -> None:
        self.calls += 1
        self.tokens_in += row.tokens_in
        self.tokens_out += row.tokens_out
        if row.cost_usd is not None:
            self.cost_usd = (self.cost_usd or 0.0) + row.cost_usd
            return
        model = self.no_price.setdefault(
            row.model or "unknown", {"calls": 0, "tokens_in": 0, "tokens_out": 0}
        )
        model["calls"] += 1
        model["tokens_in"] += row.tokens_in
        model["tokens_out"] += row.tokens_out

    def report(self) -> dict[str, object]:
        return {
            "calls": self.calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": "no price"
            if self.calls and self.cost_usd is None
            else round(self.cost_usd or 0.0, 2),
            "no_price": self.no_price,
        }


@dataclass(frozen=True, slots=True)
class UsageRepair:
    ledgers: Ledgers
    homes: Mapping[RecordHarness, RecordHome]
    prices: PriceBook
    agents: Mapping[UUID, str | None]

    def _holders(self) -> dict[str, list[UUID]]:
        holders: dict[str, list[UUID]] = defaultdict(list)
        for agent in self.agents:
            with AGENT_DB.read(self.ledgers.database(agent), timeout_s=_TIMEOUT_S) as conn:
                for call_id in booked_calls(conn):
                    holders[call_id].append(agent)
        return holders

    def _session_owners(self) -> dict[str, UUID]:
        """The Agent with a turn in a session, where there is exactly one."""
        claims: dict[str, set[UUID]] = defaultdict(set)
        for agent in self.agents:
            with AGENT_DB.read(self.ledgers.database(agent), timeout_s=_TIMEOUT_S) as conn:
                for session_id in turn_sessions(conn):
                    claims[session_id].add(agent)
        return {session: min(agents) for session, agents in claims.items() if len(agents) == 1}

    def duplicates(self, *, write: bool) -> dict[str, object]:
        owners = self._session_owners()
        drops: dict[UUID, list[str]] = defaultdict(list)
        kept: dict[tuple[str, UUID, UUID], int] = defaultdict(int)
        unresolved = 0
        for call_id, holders in self._holders().items():
            if len(holders) == 1:
                continue
            session = session_of(call_id)
            owner = owners.get(session)
            if owner is None or owner not in holders:
                unresolved += 1
                continue
            for agent in holders:
                if agent != owner:
                    drops[agent].append(call_id)
                    kept[session, owner, agent] += 1

        def drop(conn: Connection, calls: Sequence[str]) -> int:
            return sum(
                conn.execute(
                    "DELETE FROM host_llm_usage_ledger WHERE call_id = ?", (call_id,)
                ).rowcount
                for call_id in calls
            )

        written = 0
        if write:
            for agent, calls in drops.items():
                written += self.ledgers.change(
                    "drop-duplicates", agent, calls, lambda conn, calls=calls: drop(conn, calls)
                )
        return {
            "rows": sum(map(len, drops.values())),
            "sessions": [
                {"session": session, "kept_by": str(owner), "dropped_from": str(agent), "rows": n}
                for (session, owner, agent), n in sorted(kept.items(), key=str)
            ],
            "unresolved_calls": unresolved,
            "backup_bytes": self.ledgers.backup_bytes(drops),
            "written": written,
        }

    def missing(self, *, write: bool) -> dict[str, object]:
        holders = self._holders()
        owners = {call_key(call): (agents[0], call) for call, agents in holders.items()}
        session_owners = self._session_owners()
        totals: dict[str, _Total] = defaultdict(_Total)
        changed: list[UUID] = []
        corrected = written = 0
        for agent, model in self.agents.items():
            with AGENT_DB.read(self.ledgers.database(agent), timeout_s=_TIMEOUT_S) as conn:
                rows = missing_usage(
                    conn,
                    agent,
                    self.homes,
                    session_owners=session_owners,
                    owners=owners,
                    model=model,
                    now=self.ledgers.now,
                    prices=self.prices,
                )
            if not rows:
                continue
            changed.append(agent)
            for row in rows:
                if row.call_id in holders:
                    corrected += 1
                else:
                    totals[row.call_id.split(":", 1)[0]].add(row)
            if write:
                written += self.ledgers.change(
                    "add-missing",
                    agent,
                    [row.call_id for row in rows],
                    lambda conn, rows=rows: _add(conn, rows),
                )
        return {
            "agents": len(changed),
            "by_cli": {cli: total.report() for cli, total in sorted(totals.items())},
            # Booked before the record had the whole reply.
            "corrected_calls": corrected,
            "backup_bytes": self.ledgers.backup_bytes(changed),
            "written": written,
        }

    def unpriced(self, *, write: bool) -> dict[str, object]:
        total = _Total()
        changed: list[UUID] = []
        fillable = written = 0
        for agent in self.agents:
            with AGENT_DB.read(self.ledgers.database(agent), timeout_s=_TIMEOUT_S) as conn:
                rows = unpriced_usage(conn, self.prices)
            for row in rows:
                total.add(row)
            priced = [row for row in rows if row.priced]
            if not priced:
                continue
            fillable += len(priced)
            changed.append(agent)
            if write:
                written += self.ledgers.change(
                    "fill-prices",
                    agent,
                    [row.call_id for row in priced],
                    lambda conn, rows=priced: _fill(conn, rows),
                )
        return {
            **total.report(),
            "fillable_rows": fillable,
            "backup_bytes": self.ledgers.backup_bytes(changed),
            "written": written,
        }

    def _skipped(self) -> dict[str, int]:
        total = Counter[str]()
        for agent in self.agents:
            with AGENT_DB.read(self.ledgers.database(agent), timeout_s=_TIMEOUT_S) as conn:
                total += skipped_rows(conn)
        return dict(sorted(total.items()))

    def run(self, switches: Collection[Switch], *, free_bytes: int) -> dict[str, object]:
        """Report all three findings, and write those of `switches`."""
        steps: Mapping[Switch, Callable[..., dict[str, object]]] = {
            "drop-duplicates": self.duplicates,
            "add-missing": self.missing,
            "fill-prices": self.unpriced,
        }
        found = {name: step(write=False) for name, step in steps.items()}
        backups = sum(
            size for name in switches if isinstance(size := found[name]["backup_bytes"], int)
        )
        if switches and free_bytes < 2 * backups:
            raise SystemExit(
                f"Nothing written: the backups need {backups} bytes, and twice that must be free, "
                f"but only {free_bytes} bytes are."
            )
        done = {
            name: step(write=True) if name in switches else found[name]
            for name, step in steps.items()
        }
        return {**done, "skipped_rows": self._skipped()}


def _add(conn: Connection, rows: Sequence[HostUsageRow]) -> int:
    # The Host may have booked some of them since they were read.
    booked = {call_key(call_id): call_id for call_id in booked_calls(conn)}
    return upsert_usage_rows(
        conn,
        [row for row in rows if booked.get(call_key(row.call_id), row.call_id) == row.call_id],
    )


def _fill(conn: Connection, rows: Sequence[HostUsageRow]) -> int:
    return sum(
        conn.execute(
            "UPDATE host_llm_usage_ledger SET cost_usd = ?, priced = 1 "
            "WHERE call_id = ? AND cost_usd IS NULL",
            (row.cost_usd, row.call_id),
        ).rowcount
        for row in rows
    )


def open_repair(home: Path, user_home: Path, now: datetime) -> UsageRepair:
    with HOST_DB.read(home / "state" / "host.db", timeout_s=_TIMEOUT_S) as conn:
        agents = hosted_agents(conn)
    return UsageRepair(Ledgers(home, now), record_homes(user_home), load_price_book(), agents)


def main(argv: Sequence[str]) -> int:
    user_home = resolve_user_home().resolve()
    parser = argparse.ArgumentParser(description="Repair the ledgers' external CLI calls.")
    _ = parser.add_argument("--home", type=Path, default=host_home(os.environ, user_home=user_home))
    for switch in ("--add-missing", "--drop-duplicates", "--fill-prices"):
        _ = parser.add_argument(switch, action="store_true")
    args = _Args()
    _ = parser.parse_args(list(argv), namespace=args)
    repair = open_repair(args.home, user_home, datetime.now(UTC))
    chosen: Mapping[Switch, bool] = {
        "drop-duplicates": args.drop_duplicates,
        "add-missing": args.add_missing,
        "fill-prices": args.fill_prices,
    }
    report = repair.run(
        [name for name, on in chosen.items() if on], free_bytes=disk_usage(args.home).free
    )
    _ = sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
