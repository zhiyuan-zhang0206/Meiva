# meiva:note
# The page ledger's pure core: records, reconciliation and the close decisions.
#
# A page this stack created has a hard deadline and an owner. Both are kept as one
# record per Chrome page target (``PageRecord``, keyed by the CDP target id, which
# is stable for the life of the Chrome process) so they survive a browser-mcp
# daemon restart; chrome-devtools-mcp's own page numbers do not (they restart with
# the upstream process). The effects -- reading Chrome, closing a target, the file
# -- live in ``page_lifecycle``; this module only decides.
#
# The record is the one basis for closing a page, and it is written when the stack
# CREATES the page (an isolated-context page too). The ``Meiva #<uuid>`` tab group is
# only the check that the user has not taken the page: a record is ``grouped`` once
# Chrome has shown the page in its owner's group, and from then on a page that is
# no longer in that group was taken by the user -- its record is dropped and the
# page is never closed. A record that never became grouped (an isolated context, a
# grouping that failed) is closed at its deadline.
#
# A page in an agent group with no record is never closed: the tab-group worker
# files tabs by URL when it restores a layout, so a user's tab can sit in an agent
# group, and closing it on that evidence would close the user's tab. A Chrome
# restart leaves the restored tabs without records; the user closes them.
#
# A page the user took is never closed: a grouped record whose page left its owner's
# group, and an ungrouped record whose page sits in any group that is not its
# owner's (the user's own ``Work`` group, another agent's), lose their record.
#
# Deadlines are wall-clock epoch seconds. A monotonic clock does not survive the
# process, and this ledger exists to outlive it.
#
# The file format carries the fields of this version only: ``LEDGER_VERSION`` stays 1
# and a file of any other shape is rejected whole (read as empty).

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from uuid import UUID

# meiva:note
# Hard cap on one renewal grant (24 hours).
MAX_GRANT_SECONDS = 86_400.0

LEDGER_VERSION = 1


# meiva:note
# Chrome's tabs as the ledger needs them, read fresh and never remembered.
#
# ``pages``: every open page target with its URL. ``agent_groups``: the agent
# each page target belongs to by its tab group's title (``Meiva #<uuid>``); a
# target missing from it is in no agent group. ``other_groups``: page targets in
# a tab group whose title is not an agent's (the user's own groups).
@dataclass(frozen=True)
class TabState:
    pages: Mapping[str, str]
    agent_groups: Mapping[str, UUID]
    other_groups: frozenset[str] = frozenset()


# meiva:note
# A stack-created page: its owner, deadline (epoch seconds), whether Chrome has
# shown it in the owner's group (``grouped``) and the URL last seen.
@dataclass(frozen=True)
class PageRecord:
    owner: UUID
    expires_at: float
    grouped: bool
    url: str = ""


# meiva:note
# A recorded page that is past its deadline (or is being released).
@dataclass(frozen=True)
class ExpiredPage:
    target_id: str
    owner: UUID
    url: str
    grouped: bool


# meiva:note
# The outcome of one reconciliation.
#
# ``records`` is what to persist; it still holds the ``due`` pages (the caller
# removes each one once Chrome no longer has it). ``taken``: records of pages
# that were in their owner's group and no longer are: the user took them.
# ``unrecorded``: pages in an agent group with no record. ``due``: records past
# their deadline.
@dataclass(frozen=True)
class Reconciled:
    records: dict[str, PageRecord]
    taken: tuple[str, ...]
    unrecorded: int
    due: tuple[ExpiredPage, ...]


def _in_owner_group(record: PageRecord, target_id: str, tabs: TabState) -> bool:
    return tabs.agent_groups.get(target_id) == record.owner


# meiva:note
# Whether the user has taken the page: a grouped record whose page is no longer in
# its owner's group, or an ungrouped record whose page sits in some other group.
def is_taken(record: PageRecord, target_id: str, tabs: TabState) -> bool:
    if target_id not in tabs.pages:
        return False
    if record.grouped:
        return not _in_owner_group(record, target_id, tabs)
    elsewhere = target_id in tabs.other_groups or target_id in tabs.agent_groups
    return elsewhere and not _in_owner_group(record, target_id, tabs)


# meiva:note
# Bring the records in line with Chrome's tabs and say which pages are due.
# meiva:note
# The records of pages Chrome still has: a grouped record whose page left its
# owner's group is the user's now (returned in `taken`, no longer kept); a record
# first seen in its owner's group becomes grouped; the URL follows the page.
def _surviving(
    records: Mapping[str, PageRecord], tabs: TabState
) -> tuple[dict[str, PageRecord], list[str]]:
    kept: dict[str, PageRecord] = {}
    taken: list[str] = []
    for target_id, record in records.items():
        if target_id not in tabs.pages:
            continue
        if is_taken(record, target_id, tabs):
            taken.append(target_id)
            continue
        kept[target_id] = replace(
            record,
            grouped=record.grouped or _in_owner_group(record, target_id, tabs),
            url=tabs.pages[target_id],
        )
    return kept, taken


def _due(records: Mapping[str, PageRecord], now: float) -> tuple[ExpiredPage, ...]:
    return tuple(
        ExpiredPage(t, r.owner, r.url, r.grouped) for t, r in records.items() if now >= r.expires_at
    )


def reconcile(
    records: Mapping[str, PageRecord],
    tabs: TabState,
    *,
    now: float,
) -> Reconciled:
    kept, taken = _surviving(records, tabs)
    unrecorded = sum(
        1 for target_id in tabs.agent_groups if target_id in tabs.pages and target_id not in records
    )
    return Reconciled(
        records=kept,
        taken=tuple(taken),
        unrecorded=unrecorded,
        due=_due(kept, now),
    )


# meiva:note
# The last check before a close, on a fresh read of Chrome: the page is still
# there, the browser would keep another page, and a grouped page is still in its
# owner's group (a page the user took since the last reconciliation stays).
def may_close(record: PageRecord, target_id: str, tabs: TabState) -> bool:
    if target_id not in tabs.pages or len(tabs.pages) <= 1:
        return False
    return not is_taken(record, target_id, tabs)


# meiva:note
# Every page ``agent_id`` created that Chrome still has.
def agent_pages(
    records: Mapping[str, PageRecord], tabs: TabState, agent_id: UUID
) -> list[ExpiredPage]:
    return [
        ExpiredPage(t, agent_id, r.url, r.grouped)
        for t, r in records.items()
        if r.owner == agent_id and t in tabs.pages
    ]


# meiva:note
# The one page of ``agent_id`` (recorded, still open) showing ``url``, else None.
#
# How a page number of a fresh chrome-devtools-mcp process is tied back to a
# target: only an unambiguous match counts.
def target_of_url(
    records: Mapping[str, PageRecord], tabs: TabState, agent_id: UUID, url: str
) -> str | None:
    matches = [t for t, r in records.items() if r.owner == agent_id and tabs.pages.get(t) == url]
    return matches[0] if len(matches) == 1 else None
