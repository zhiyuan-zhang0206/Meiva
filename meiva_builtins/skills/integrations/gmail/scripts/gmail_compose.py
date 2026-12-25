# meiva:note
# What a reply, a forward or a send says, as values: who a reply goes to, the subject and the
# threading headers, the quoted body of a forward, the recipient lists and the JSON summary of
# a composed message. Building the message, reading attachments and the SMTP/IMAP writes live
# in smtp.py.

from __future__ import annotations

from dataclasses import dataclass
from email.message import EmailMessage

from gmail_auth import GmailError
from gmail_headers import addr_list, body_text, header

from base.host.boundary.untyped import object_of


# meiva:note
# The recipients and threading of a reply. `references` is the original's References chain
# extended with its Message-Id.
@dataclass(frozen=True)
class ReplyPlan:
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    in_reply_to: str | None
    references: str | None


@dataclass(frozen=True)
class ForwardPlan:
    subject: str
    body: str


# meiva:note
# A recipient argument as bare addresses: a comma-separated string is parsed, a list is used
# as given, None is empty.
def recipient_list(value: str | list[str] | None) -> list[str]:
    return addr_list(value) if isinstance(value, str) else list(value or [])


# meiva:note
# Format an RFC 5322 Message-Id from an authenticated account address and an entry-supplied token.
def message_id(account: str, token: str) -> str:
    return f"<{token}@{account.rsplit('@', 1)[-1]}>"


def _prefixed(subject: str, prefix: str) -> str:
    stripped = subject.strip()
    return stripped if stripped.lower().startswith(prefix.lower()) else f"{prefix} {stripped}"


# meiva:note
# The original To+Cc minus the reply's recipients and our own address, in first-seen order.
def _reply_all_cc(orig: EmailMessage, to: list[str], account: str) -> list[str]:
    cc: list[str] = []
    seen = {a.lower() for a in to} | {account.lower()}
    for addr in addr_list(header(orig, "To")) + addr_list(header(orig, "Cc")):
        if addr.lower() not in seen:
            cc.append(addr)
            seen.add(addr.lower())
    return cc


# meiva:note
# Reply to `orig` (found as `message_id`) from `account`. It goes to the original sender
# (`Reply-To` if set, else `From`), threads with In-Reply-To and References, and prefixes the
# subject `Re:`; `reply_all` adds the original To+Cc minus our own address.
def plan_reply(orig: EmailMessage, message_id: str, account: str, reply_all: bool) -> ReplyPlan:
    to = addr_list(header(orig, "Reply-To")) or addr_list(header(orig, "From"))
    if not to:
        raise GmailError(f"cannot reply to {message_id!r}: original has no Reply-To/From address")
    cc = _reply_all_cc(orig, to, account) if reply_all else []
    orig_mid = (header(orig, "Message-Id") or "").strip()
    references = (
        " ".join(p for p in [(header(orig, "References") or "").strip(), orig_mid] if p) or None
    )
    return ReplyPlan(
        to=tuple(to),
        cc=tuple(cc),
        subject=_prefixed(header(orig, "Subject") or "", "Re:"),
        in_reply_to=orig_mid or None,
        references=references,
    )


# meiva:note
# Forward `orig` with the optional `note` above a Gmail-style quote of the original (a header
# block plus the extracted body text); the subject is prefixed `Fwd:`.
def plan_forward(orig: EmailMessage, note: str) -> ForwardPlan:
    quoted = "\n".join(
        [
            "---------- Forwarded message ----------",
            f"From: {(header(orig, 'From') or '').strip()}",
            f"Date: {(header(orig, 'Date') or '').strip()}",
            f"Subject: {(header(orig, 'Subject') or '').strip()}",
            f"To: {(header(orig, 'To') or '').strip()}",
            "",
            body_text(orig),
        ]
    )
    body = (note.strip() + "\n\n" + quoted) if note.strip() else quoted
    return ForwardPlan(subject=_prefixed(header(orig, "Subject") or "", "Fwd:"), body=body)


# meiva:note
# The JSON summary of a message. get_content() raises on a multipart (attachment) message, so
# the body is read via get_body, which returns the message itself when it is single-part.
def msg_summary(msg: EmailMessage) -> dict[str, object]:
    body_part = msg.get_body(preferencelist=("plain",))
    return {
        "message_id": (header(msg, "Message-Id") or "").strip().strip("<>") or None,
        "from": header(msg, "From"),
        "to": header(msg, "To"),
        "cc": header(msg, "Cc"),
        "subject": header(msg, "Subject"),
        "in_reply_to": (header(msg, "In-Reply-To") or "").strip().strip("<>") or None,
        "attachments": [a.get_filename() for a in msg.iter_attachments()],
        # meiva:note
        # `get_content` answers `Any`; the summary reports the composed body as text.
        "body": str(object_of(body_part.get_content)).strip() if body_part else "",
    }


def sent_summary(msg: EmailMessage, *, sent: bool) -> dict[str, object]:
    return {"sent": sent, **msg_summary(msg)}
