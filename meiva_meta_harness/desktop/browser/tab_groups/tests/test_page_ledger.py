# meiva:note
# The page ledger's pure decisions: what a record proves, what the tab group only
# checks, and the last check before a close.
from __future__ import annotations

from uuid import UUID

import pytest

from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser.tab_groups.grouping import agent_id_of_title, group_title
from meiva_meta_harness.desktop.browser.tab_groups.page_ledger import (
    PageRecord,
    Reconciled,
    TabState,
    agent_pages,
    is_taken,
    may_close,
    reconcile,
    target_of_url,
)
from meiva_meta_harness.desktop.browser.tab_groups.page_store import dump_records, parse_records

_OWNER = agent_uuid(7)
NOW = 1_000_000.0


def _tabs(pages: dict[str, str], groups: dict[str, UUID] | None = None) -> TabState:
    return TabState(pages=pages, agent_groups=groups or {})


def _rec(
    owner: UUID = _OWNER,
    expires_at: float = NOW + 100,
    *,
    grouped: bool = True,
    url: str = "",
) -> PageRecord:
    return PageRecord(owner, expires_at, grouped=grouped, url=url)


def _reconcile(records: dict[str, PageRecord], tabs: TabState, *, now: float = NOW) -> Reconciled:
    return reconcile(records, tabs, now=now)


# meiva:note
# ── The group title is the identity ─────────────────────────────────────────


def test_agent_id_of_title_is_the_exact_inverse_of_group_title() -> None:
    for agent_id in (agent_uuid(0), agent_uuid(7), agent_uuid(305), agent_uuid(10**6)):
        assert agent_id_of_title(group_title(agent_id)) == agent_id


def test_agent_id_of_title_rejects_the_retired_short_title() -> None:
    assert group_title(agent_uuid(7)) == f"Meiva #{agent_uuid(7)}"
    assert agent_id_of_title("M #7") is None


@pytest.mark.parametrize(
    "title",
    [
        None,
        "",
        "Work",
        "M #",
        "M #x",
        "M #07",
        "M #7 ",
        " M #7",
        "meiva #7",
        "M #-1",
        "M #+7",
        "M #7.0",
        "M #\u0663",
        "M #7 (old)",
        "Meiva #",
        "Meiva #x",
        "Meiva #07",
        "Meiva #7 ",
        " Meiva #7",
        "Meiva  #7",
        "Meiva #-1",
        "Meiva #7.0",
        "Meiva #7 (old)",
        "MEIVA #7",
        agent_uuid(7),
    ],
)
def test_agent_id_of_title_rejects_every_other_title(title: object) -> None:
    assert agent_id_of_title(title) is None


# meiva:note
# ── The record proves the page is ours; the group only says the user has not taken it ──


def test_an_ungrouped_record_is_due_at_its_deadline_without_any_group() -> None:
    tabs = _tabs({"T1": "https://iso/", "T2": "https://u/"})
    live = _reconcile({"T1": _rec(grouped=False, expires_at=NOW + 5)}, tabs)
    assert live.due == ()
    due = _reconcile({"T1": _rec(grouped=False, expires_at=NOW - 1)}, tabs)
    assert [(p.target_id, p.owner, p.grouped) for p in due.due] == [("T1", agent_uuid(7), False)]
    assert "T1" in due.records


def test_a_record_becomes_grouped_the_first_time_chrome_shows_it_in_its_owners_group() -> None:
    tabs = _tabs({"T1": "https://a/", "T2": "https://u/"}, {"T1": agent_uuid(7)})
    result = _reconcile({"T1": _rec(grouped=False)}, tabs)
    assert result.records["T1"].grouped


def test_a_grouped_page_that_left_its_owners_group_is_taken_and_never_due() -> None:
    # meiva:note
    # in no group, or in another agent's group
    for groups in ({}, {"T1": agent_uuid(9)}):
        tabs = _tabs({"T1": "https://a/", "T2": "https://u/"}, groups)
        result = _reconcile({"T1": _rec(expires_at=NOW - 1)}, tabs)
        assert result.taken == ("T1",)
        assert result.records == {} and result.due == ()


def test_a_due_grouped_page_in_its_group_is_due() -> None:
    tabs = _tabs({"T1": "https://a/", "T2": "https://u/"}, {"T1": agent_uuid(7)})
    result = _reconcile({"T1": _rec(expires_at=NOW - 1)}, tabs)
    assert [p.target_id for p in result.due] == ["T1"]


def test_a_record_exactly_at_its_deadline_is_due_and_one_second_before_is_not() -> None:
    tabs = _tabs({"T1": "https://a/"}, {"T1": agent_uuid(7)})
    assert _reconcile({"T1": _rec(expires_at=NOW)}, tabs).due
    assert not _reconcile({"T1": _rec(expires_at=NOW + 1)}, tabs).due


def test_a_record_of_a_target_chrome_lacks_is_dropped() -> None:
    tabs = _tabs({"T1": "https://a/"}, {"T1": agent_uuid(7)})
    result = _reconcile({"T1": _rec(), "T9": _rec()}, tabs)
    assert set(result.records) == {"T1"}


def test_the_url_of_a_record_follows_the_page() -> None:
    tabs = _tabs({"T1": "https://now/"}, {"T1": agent_uuid(7)})
    assert _reconcile({"T1": _rec(url="https://before/")}, tabs).records["T1"].url == "https://now/"


# meiva:note
# ── No routine adoption ─────────────────────────────────────────────────────


def test_a_page_in_an_agent_group_without_a_record_is_never_closed() -> None:
    tabs = _tabs(
        {"T1": "https://a/", "T2": "https://b/"}, {"T1": agent_uuid(7), "T2": agent_uuid(9)}
    )
    result = _reconcile({}, tabs)
    assert result.records == {} and result.due == () and result.unrecorded == 2


def test_a_page_in_no_group_without_a_record_is_not_looked_at() -> None:
    result = _reconcile({}, _tabs({"T1": "https://user/", "T2": "https://work/"}))
    assert result.records == {} and result.unrecorded == 0 and result.due == ()


# meiva:note
# ── A Chrome restart leaves restored tabs unrecorded ────────────────────────


def test_a_restored_tab_without_a_record_is_not_closed() -> None:
    tabs = _tabs({"N1": "https://a/", "U": "https://u/"}, {"N1": agent_uuid(7)})
    result = _reconcile({"OLD": _rec(expires_at=NOW - 1, url="https://a/")}, tabs)
    assert result.records == {} and result.due == () and result.unrecorded == 1


# meiva:note
# ── The last check before a close ───────────────────────────────────────────


def test_may_close_rechecks_presence_group_and_the_last_page() -> None:
    grouped, ungrouped = _rec(), _rec(grouped=False)
    two = _tabs({"T1": "a", "T2": "b"}, {"T1": agent_uuid(7)})
    assert may_close(grouped, "T1", two) and may_close(ungrouped, "T1", two)
    # meiva:note
    # gone
    assert not may_close(grouped, "T9", two)
    # meiva:note
    # the user took it out of the group
    assert not may_close(grouped, "T2", two)
    # meiva:note
    # an ungrouped record never depended on the group
    assert may_close(ungrouped, "T2", two)
    # meiva:note
    # the browser's last page
    assert not may_close(grouped, "T1", _tabs({"T1": "a"}, {"T1": agent_uuid(7)}))
    # meiva:note
    # another's group
    assert not may_close(grouped, "T1", _tabs({"T1": "a", "T2": "b"}, {"T1": agent_uuid(9)}))


def test_agent_pages_returns_every_recorded_open_page_of_the_agent() -> None:
    tabs = _tabs({"T1": "a", "T2": "b", "U": "u"}, {"T1": agent_uuid(7), "T2": agent_uuid(7)})
    records = {"T1": _rec(), "T2": PageRecord(agent_uuid(7), NOW, grouped=True)}
    assert [p.target_id for p in agent_pages(records, tabs, agent_uuid(7))] == ["T1", "T2"]
    assert [p.target_id for p in _reconcile(records, tabs, now=NOW + 1).due] == ["T2"]


def test_an_ungrouped_record_whose_page_sits_in_any_other_group_is_taken() -> None:
    for tabs in (
        # meiva:note
        # the user's own group
        TabState({"T1": "a", "U": "u"}, {}, frozenset({"T1"})),
        # meiva:note
        # another agent's group
        TabState({"T1": "a", "U": "u"}, {"T1": agent_uuid(9)}),
    ):
        result = _reconcile({"T1": _rec(grouped=False, expires_at=NOW - 1)}, tabs)
        assert result.taken == ("T1",) and result.records == {} and result.due == ()
        assert not may_close(_rec(grouped=False), "T1", tabs)


def test_an_ungrouped_record_in_its_owners_group_becomes_grouped_not_taken() -> None:
    tabs = _tabs({"T1": "a", "U": "u"}, {"T1": agent_uuid(7)})
    result = _reconcile({"T1": _rec(grouped=False)}, tabs)
    assert result.taken == () and result.records["T1"].grouped


def test_a_page_in_any_group_is_not_a_user_tab_in_no_group() -> None:
    tabs = _tabs({"T1": "a", "U": "u"})
    assert not is_taken(_rec(grouped=False), "T1", tabs)
    assert not is_taken(_rec(grouped=False), "GONE", tabs)
    tabs = _tabs({"T1": "a", "T2": "b", "T3": "c"}, {"T1": agent_uuid(7)})
    records = {
        "T1": _rec(),
        "T2": _rec(grouped=False),
        "T3": _rec(owner=agent_uuid(8)),
        "T9": _rec(),
    }
    assert [p.target_id for p in agent_pages(records, tabs, agent_uuid(7))] == ["T1", "T2"]
    assert agent_pages(records, tabs, agent_uuid(99)) == []


def test_target_of_url_needs_exactly_one_match_among_the_agents_own_recorded_pages() -> None:
    tabs = _tabs({"T1": "https://a/", "T2": "https://a/", "T3": "https://b/", "T4": "https://c/"})
    records = {
        t: _rec(owner=agent_uuid(8) if t == "T4" else agent_uuid(7))
        for t in ("T1", "T2", "T3", "T4")
    }
    assert target_of_url(records, tabs, agent_uuid(7), "https://b/") == "T3"
    assert target_of_url(records, tabs, agent_uuid(7), "https://a/") is None
    assert target_of_url(records, tabs, agent_uuid(7), "https://c/") is None


# meiva:note
# ── The file format ─────────────────────────────────────────────────────────


def test_a_ledger_round_trips_through_the_file_format() -> None:
    records = {
        "T2": _rec(agent_uuid(8), 12.5, grouped=False, url="https://x/"),
        "T1": _rec(agent_uuid(7), 1.7e9, url="u"),
        "T3": PageRecord(agent_uuid(9), 5.0, grouped=True, url="v"),
    }
    assert parse_records(dump_records(records)) == records
    assert parse_records(dump_records({})) == {}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "null",
        "[]",
        '{"pages": {}}',
        '{"version": 2, "pages": {}}',
        '{"version": 1, "migrated": true, "pages": {}}',
        '{"version": 1, "pages": []}',
        '{"version": 1, "pages": {"T1": []}}',
        '{"version": 1, "pages": {"T1": {"owner": "01900000-0000-7000-8000-000000000007", "expires_at": 1}}}',
        '{"version": 1, "pages": {"T1": {"owner": "01900000-0000-7000-8000-000000000007", "expires_at": 1, "grouped": true, "url": "", "adopted": false}}}',
        '{"version": 1, "pages": {"T1": {"owner": 7.5, "expires_at": 1, "grouped": true, "url": ""}}}',
        '{"version": 1, "pages": {"T1": {"owner": "01900000-0000-7000-8000-000000000007", "expires_at": NaN, "grouped": true, "url": ""}}}',
        '{"version": 1, "pages": {"T1": {"owner": "01900000-0000-7000-8000-000000000007", "expires_at": 1, "grouped": 1, "url": ""}}}',
    ],
)
def test_a_file_that_is_not_exactly_the_format_is_rejected_whole(text: str) -> None:
    with pytest.raises((ValueError, TypeError)):
        parse_records(text)
