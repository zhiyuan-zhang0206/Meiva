# meiva:note
# Tests of what the gmail skill decides, as values.
#
# The mailbox itself (IMAP/SMTP against Google) never runs here. The credential parsing, the
# header and body reading, the Gmail queries, the reading of IMAP answers and the reply and
# forward plans are functions over values; each is called with the value it decides on and its
# return value is asserted. The shells that execute them are tested in test_gmail_shell.py.


from __future__ import annotations

from email.message import EmailMessage, Message

import pytest

from meiva_builtins.skills.tests.gmail.gmail_modules import load_gmail_modules

M = load_gmail_modules()
auth = M.auth
headers = M.headers
wire = M.wire
queries = M.queries
compose = M.compose
feed = M.feed

NOW_TS = 1_800_000_000


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("My Newsletter <newsletter.example.com>", "newsletter.example.com"),
        (None, None),
    ],
)
def test_parse_list_id(raw: str | None, expected: str | None) -> None:
    assert headers.parse_list_id(raw) == expected


def test_html_to_text_strips_scripts() -> None:
    result = headers._html_to_text("<html><script>alert('x')</script><body>Content</body></html>")
    assert "Content" in result
    assert "alert" not in result


def test_body_text_prefers_the_plain_part() -> None:
    msg = EmailMessage()
    msg.set_content("plain body\n")
    msg.add_alternative("<p>html body</p>", subtype="html")
    assert headers.body_text(msg) == "plain body"


def test_body_text_falls_back_to_stripped_html() -> None:
    msg = EmailMessage()
    msg.set_content("<p>only <b>html</b></p>", subtype="html")
    assert headers.body_text(msg) == "only html"


def test_iso_converts_other_zones_to_utc() -> None:
    assert headers.iso("Mon, 21 Jun 2026 15:30:00 +0200") == "2026-06-21T13:30:00Z"


def test_meta_extracts_fields() -> None:
    msg: Message[str, str] = Message()
    msg["Message-Id"] = "<abc123@example.com>"
    msg["List-Id"] = "My List <newsletter.example.com>"
    msg["From"] = "sender@example.com"
    msg["Subject"] = "Test Subject"
    msg["Date"] = "Mon, 21 Jun 2026 15:30:00 +0000"

    assert headers.meta(msg) == {
        "message_id": "abc123@example.com",
        "list_id": "newsletter.example.com",
        "from": "sender@example.com",
        "subject": "Test Subject",
        "date": "2026-06-21T15:30:00Z",  # time-bomb-ok: a parsed header value, not a window
    }


def test_addr_list_with_names() -> None:
    assert headers.addr_list("Alice <a@b.com>, Bob <c@d.com>") == ["a@b.com", "c@d.com"]


def test_since_to_ts_days() -> None:
    assert queries.since_to_ts("30d", NOW_TS) == NOW_TS - 30 * 86400


def test_since_to_ts_refuses_an_unreadable_window() -> None:
    with pytest.raises(ValueError, match="--since must be like 30d, 12h or 2026-05-07"):
        queries.since_to_ts("last week", NOW_TS)


def test_read_query_needs_exactly_one_selector() -> None:
    assert queries.read_query("from:boss", None) == "from:boss"
    assert queries.read_query(None, "<abc@host>") == "rfc822msgid:abc@host"
    with pytest.raises(ValueError, match="exactly one"):
        queries.read_query(None, None)
    with pytest.raises(ValueError, match="exactly one"):
        queries.read_query("from:boss", "<abc@host>")


def test_discover_query_parenthesizes_the_net_so_the_window_binds_all_of_it() -> None:
    assert queries.discover_query(None) == "(category:updates OR category:forums)"
    assert queries.discover_query(NOW_TS) == f"(category:updates OR category:forums) after:{NOW_TS}"


def test_xgm_escapes_quotes() -> None:
    assert wire.xgm('subject:"hello world"') == '"subject:\\"hello world\\""'


def test_search_response_names_the_matching_ids() -> None:
    assert wire.parse_search_response("OK", [b"3 7 12"], "q") == [b"3", b"7", b"12"]
    assert wire.parse_search_response("OK", [b""], "q") == []
    assert wire.parse_search_response("OK", [None], "q") == []
    assert wire.parse_search_response("OK", [], "q") == []


def test_search_response_gmail_refusal_in_the_data_line_raises() -> None:
    with pytest.raises(auth.GmailError, match=r"Gmail refused the search 'list:\*'"):
        wire.parse_search_response("OK", [b"[SERVERBUG] infeasible query"], "list:*")


def test_recent_is_newest_first_and_windowed() -> None:
    ids = [b"1", b"2", b"3", b"4"]
    assert wire.recent(ids, None) == [b"4", b"3", b"2", b"1"]
    assert wire.recent(ids, 2) == [b"4", b"3"]
    assert wire.recent(ids, 0) == []
    assert wire.recent(ids, 99) == [b"4", b"3", b"2", b"1"]


def test_drafts_folder_is_found_by_its_special_use_attribute() -> None:
    lines = [
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"',
        b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"',
    ]
    assert wire.parse_drafts_folder(lines) == "[Gmail]/Drafts"


def test_body_arg_rejects_empty() -> None:
    with pytest.raises(ValueError, match="no body"):
        feed.body_arg("", "")


def _message(**hdrs: str) -> EmailMessage:
    msg = EmailMessage()
    for key, value in hdrs.items():
        msg[key.replace("_", "-")] = value
    msg.set_content("Hello world")
    return msg


def _original(**hdrs: str) -> EmailMessage:
    return _message(**{"Message_Id": "<orig@x>", "Subject": "Quarterly plan", **hdrs})


def test_reply_goes_to_the_reply_to_address_and_threads() -> None:
    orig = _original(From="Boss <boss@x>", Reply_To="desk@x", References="<root@x>")
    plan = compose.plan_reply(orig, "<orig@x>", "me@x", reply_all=False)
    assert plan.to == ("desk@x",)
    assert plan.cc == ()
    assert plan.subject == "Re: Quarterly plan"
    assert plan.in_reply_to == "<orig@x>"
    assert plan.references == "<root@x> <orig@x>"


def test_reply_all_ccs_the_original_recipients_minus_us_and_the_reply_targets() -> None:
    orig = _original(From="boss@x", To="Me <ME@x>, peer@x, boss@x", Cc="peer@x, other@x")
    plan = compose.plan_reply(orig, "<orig@x>", "me@x", reply_all=True)
    assert plan.to == ("boss@x",)
    assert plan.cc == ("peer@x", "other@x")


def test_reply_to_a_message_without_a_sender_raises() -> None:
    msg = EmailMessage()
    msg.set_content("x")
    with pytest.raises(auth.GmailError, match="no Reply-To/From address"):
        compose.plan_reply(msg, "<orig@x>", "me@x", reply_all=False)


def test_forward_quotes_the_original_below_the_note() -> None:
    orig = _original(From="boss@x", To="me@x", Date="Sun, 21 Jun 2026 15:30:00 +0000")
    plan = compose.plan_forward(orig, "FYI")
    assert plan.subject == "Fwd: Quarterly plan"
    assert plan.body == (
        "FYI\n\n---------- Forwarded message ----------\n"
        "From: boss@x\nDate: Sun, 21 Jun 2026 15:30:00 +0000\n"
        "Subject: Quarterly plan\nTo: me@x\n\nHello world"
    )


def test_account_is_the_acct_label_of_the_keychain_dump() -> None:
    dump = (
        'class: "genp"\nattributes:\n    "acct"<blob>="stored@example.com"\n    "svce"<blob>="x"\n'
    )
    assert auth.account_from_keychain_dump(dump) == "stored@example.com"


def test_message_id_uses_injected_token_and_account_domain() -> None:
    assert compose.message_id("me@example.com", "123.456") == "<123.456@example.com>"
