# meiva:note
# What a record on its way to disk must not carry: a credential, recognised by its name or by its
# own shape. `redact_text` is the one masking rule, pure so that a `"strict"` module can share it.
# The process-wide loguru patcher (`base.log.redaction`) runs it before every handler, so the human
# stream, the per-process file sink and the event pipeline all see the same masked record; the
# persistence boundaries that store tool output and agent-authored text in agent.db and host.db (a
# Chat work item, an external agent's reported work step and its display) and a harness turn's
# error summary run it before the write. What the caller saw (an exec output returned to an agent, a
# value an operator passed in) is unchanged.
#
# By name: a URL's userinfo password; the value of a mapping key named `token`, `secret`,
# `password`, `api_key` or `authorization` (case-insensitive, also when that mapping was serialized
# into the message); an `Authorization: Bearer <credential>` header; and the value of a secret-named
# key (`MEIVA_API_TOKEN`, `DB_PASSWORD`, `OPENAI_API_KEY`, `accessToken`) in every form a tool prints
# one: `KEY=value`, `export KEY=value`, `KEY: value`, `"KEY": "value"`, `launchctl print`'s
# `"KEY" => "value"`, and a plist's `<key>KEY</key><string>value</string>`. By shape, whatever the
# key: a provider credential whose prefix names it (Anthropic `sk-ant-oat01-`, OpenAI `sk-proj-`,
# GitHub `ghp_`, Slack `xoxb-`, Google `AIza`, a long `sk-` key), a long JWT, and an AWS secret key
# printed next to its access key id. A shape keeps its provider prefix (`sk-ant-oat01-***`), so a
# reader still knows what was there, and never a body character.
#
# A key that merely contains a secret word stays visible (`token_count`, `PASSWORD_POLICY`), and so
# does a value with no prefix (a git SHA, a sha256, a UUID), because the evidence a later reader
# needs is usually right next to the credential. The asymmetry decides the edges: masking one more
# non-secret costs a little readability, missing one real password costs an irreversible leak.
# Task #5993: an exec output echoing a data-plane URL was written verbatim to agent_host.log, the
# events JSONL and the unit's output.log. Task #6594: a Bearer header value reached tool stderr.
# 2026-12-18: an agent's `launchctl print` put a Claude OAuth token into `host_turn_work_items`: the
# assignment rule read `"KEY" => "value"` as `=` followed by the value `>`, and nothing knew the
# token by its own shape.
#
# Known gaps, recorded here rather than in a pull request body, because the person who changes this
# file is the one who needs them:
#   * A secret passed as a named argument survives in `extra`; only the message text is masked.
#     `logger.info("{v}", v=secret)` loses the value from the sentence and keeps it in the record.
#     Masking by the argument's name would mean guessing, so the rule stays on the text.
#   * A value truncated mid-string (a log line cut to its length limit) has no closing quote for
#     the mapping rule to match, and half a credential is not usable. Closing it would mean
#     swallowing the rest of the line, which costs more than it saves.
#   * A credential with neither a secret-named key nor a known prefix (a random password in prose,
#     a bare 40-character AWS secret key) stays. Masking by entropy would take every hash and id a
#     reader needs with it.

from __future__ import annotations

import re

__all__ = ["REDACTED", "redact_text"]

REDACTED = "***"

# meiva:note
# A password inside a URL's userinfo, matched on raw text rather than through `urlsplit` so a value
# the parser would refuse (an outer-quoted .env line, a host it cannot read) still loses its
# password before any sink sees it. The user name stays: it names the identity the URL dials as,
# which is what makes a redacted line still diagnosable. This is the same rule as
# `base.host.net.url_text.redacted_url`, written here because `base.log` may not import `base.host`
# (the root manifest's `"log" = ["paths"]`, and `host` declares `log`).
_USERINFO_PASSWORD = re.compile(r"(://[^/\s@]*:)[^/\s@]*@")

# meiva:note
# The second rule applied to a mapping that reached the log as text: a JSON object serialized into a
# message or an exec output. The key list is exact, so `token_count`, `tokenizer` and
# `token_expires_at` keep their values.
_SECRET_IN_TEXT = re.compile(
    r'("(?:token|secret|password|api_?key|authorization)"\s*:\s*)"(?:[^"\\]|\\.)*"', re.IGNORECASE
)

# meiva:note
# An HTTP `Authorization: Bearer <token>` header echoed into free text or a Python mapping repr
# (`'Authorization': 'Bearer ...'`). Non-Bearer phrases such as "authorization callback" stay intact.
_AUTHORIZATION_BEARER = re.compile(
    r"""(?i)\b(authorization["']?\s*[:=]\s*["']?bearer\s+)([^\s"',}]+)"""
)

# meiva:note
# The secret-name rule every key/value form shares: a snake or upper-case name ending in a secret
# word (`MEIVA_API_TOKEN`, `db_password`, `AWS_SECRET_ACCESS_KEY`), a camel-case one
# (`accessToken`, `SecretAccessKey`), or one of the bare names below. The name must end at the word
# boundary, so `token_count`, `PASSWORD_POLICY` and `TOKENIZER_PATH` are not secret names. The
# hyphenated `api-key` is the HTTP header (`x-api-key: ...`).
_CREDENTIAL_NAME = (
    r"(?:[a-z][a-z0-9_]*_(?:token|password|secret|api_key|private_key|access_key)"
    r"|api[_-]?key|secret_key|private_key|access_key|password|passwd"
    r"|azure_openai_key|meiva_harness_handle"
    r"|(?-i:[A-Za-z][A-Za-z0-9]*(?:Token|Secret|Password|ApiKey|SecretKey|PrivateKey|AccessKey)))"
)

# meiva:note
# The value of a secret-named key in the forms a process prints one: `MEIVA_API_TOKEN=...`,
# `export DB_PASSWORD="..."`, `API_SECRET: ...`, `"OPENAI_API_KEY": "..."`, and `launchctl print`'s
# `"CLAUDE_CODE_OAUTH_TOKEN" => "..."`. The assignment keeps its key and quote style so the source of
# a leak remains diagnosable. `=>` is tried before `=`: read as `=`, it masked the `>` and kept the
# value. Separator whitespace stays on the line, so a YAML key that opens a nested block keeps the
# block. ASCII word boundaries, so a name right after CJK prose is still a name.
_ASSIGNED_SECRET = re.compile(
    rf"""(?i)(\b{_CREDENTIAL_NAME}\b["']?[ \t]*(?:=>|:=|[:=])[ \t]*)"""
    r"""("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^\s,"';}]+)""",
    re.ASCII,
)

# meiva:note
# A plist's `<key>CLAUDE_CODE_OAUTH_TOKEN</key>` followed by `<string>...</string>`: a LaunchAgent's
# `EnvironmentVariables` dictionary printed with `cat` or `plutil -p`'s XML form.
_PLIST_SECRET = re.compile(
    rf"(?i)(<key>[ \t]*{_CREDENTIAL_NAME}[ \t]*</key>\s*<string>)[^<]*(?=</string>)", re.ASCII
)

# meiva:note
# A credential known by its own prefix, wherever it sits: no key around it, a key the name rule does
# not know, or prose. Each alternative captures only its prefix, which is what the mask keeps, and the
# whole token is consumed. The minimum body lengths sit far below every real credential of that kind,
# so a truncated one still matches, and above a word that merely starts like one (`sk-learn`). The
# generic `sk-` rule comes last and covers the providers without a prefix of their own: DeepSeek's
# `sk-` and 32 hex digits, OpenRouter's `sk-or-v1-`, OpenAI's legacy keys. The word boundary keeps
# `task-...` and `disk-...` out.
_PREFIXED_CREDENTIAL = re.compile(
    r"\b(?:"
    r"(sk-ant-[a-z]{2,8}\d{2}-)[A-Za-z0-9_-]{8,}"
    r"|(sk-(?:proj|svcacct|admin)-)[A-Za-z0-9_-]{8,}"
    r"|(github_pat_)[A-Za-z0-9_]{20,}"
    r"|(gh[opsur]_)[A-Za-z0-9]{30,}"
    r"|(xox[abprs]-)[A-Za-z0-9-]{10,}"
    r"|(AIza)[A-Za-z0-9_-]{30,}"
    r"|(eyJ)[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{20,}"
    r"|(sk-)[A-Za-z0-9_-]{16,}"
    r")[A-Za-z0-9_-]*",
    re.ASCII,
)

# meiva:note
# The substrings at least one of which every shape above contains. A word-boundary pattern scans
# every position of a long tool output; these substring searches let a text with none of them skip it.
_PREFIX_MARKERS = ("sk-", "gh", "xox", "AIza", "eyJ")

# meiva:note
# An AWS secret access key has no prefix of its own: 40 characters of base64 are also a git SHA. It
# is recognised next to the access key id it belongs to (the console's credentials CSV, a
# `key secret` pair in a command line), and both lose their bodies. An access key id alone is an
# identifier, not a credential, and stays; the named forms (`aws_secret_access_key = ...`,
# `"SecretAccessKey": "..."`) are the name rule's.
_AWS_KEY_PAIR = re.compile(
    r"\b(AKIA|ASIA)[0-9A-Z]{16}\b([\s,:;=|\"']{1,8})[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])",
    re.ASCII,
)


# meiva:note
# `text` with every credential the rules above recognise replaced by `***`. The name rules run
# before the shape rules, so a secret-named assignment reads `KEY=***` whatever its value looked
# like. A string that carries none of them comes back unchanged and uncopied.
def redact_text(text: str) -> str:
    if "://" in text:
        text = _USERINFO_PASSWORD.sub(r"\1" + REDACTED + "@", text)
    if '"' in text:
        text = _SECRET_IN_TEXT.sub(lambda match: match.group(1) + '"' + REDACTED + '"', text)
    if "<key>" in text:
        text = _PLIST_SECRET.sub(r"\1" + REDACTED, text)
    if "=" in text or ":" in text:
        text = _AUTHORIZATION_BEARER.sub(lambda match: match.group(1) + REDACTED, text)
        text = _ASSIGNED_SECRET.sub(_mask_assignment, text)
    if any(marker in text for marker in _PREFIX_MARKERS):
        text = _PREFIXED_CREDENTIAL.sub(_keep_prefix, text)
    if "AKIA" in text or "ASIA" in text:
        text = _AWS_KEY_PAIR.sub(_mask_key_pair, text)
    return text


def _mask_assignment(match: re.Match[str]) -> str:
    quote = match[2][0]
    masked = f"{quote}{REDACTED}{quote}" if quote in {"'", '"'} else REDACTED
    return match[1] + masked


def _keep_prefix(match: re.Match[str]) -> str:
    prefix = next(group for group in match.groups() if group is not None)
    return prefix + REDACTED


def _mask_key_pair(match: re.Match[str]) -> str:
    return match[1] + REDACTED + match[2] + REDACTED
