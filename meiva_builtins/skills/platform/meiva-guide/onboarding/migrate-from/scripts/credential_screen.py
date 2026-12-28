"""The one way text from an old history gets into the report: `screen`.

It works on whole lines and fails closed. A line that looks as if it holds a credential is replaced as
a whole, because cutting out only the matched part leaves the rest of a secret behind whenever a
pattern stops short. A harmless line is sometimes lost; the report shows where.

These are heuristics. A password written as an ordinary word in a sentence can pass, so whoever turns
the report into memory still reads each line before keeping it.
"""

from __future__ import annotations

import re
import unicodedata
from typing import NewType

# Text that went through `screen`. Every field of the report that comes from a file has this type, so
# the type checker refuses a path that skips the screen.
SafeText = NewType("SafeText", str)

WITHHELD = "[line withheld: it looks like a credential]"

_KNOWN_SHAPES = re.compile(
    r"""
      \beyJ[\w-]{8,}                              # JSON Web Token
    | \b(?:sk|rk|pk)[-_][\w-]{8,}                 # Anthropic, OpenAI, Stripe
    | \bgh[a-z]_\w{10,} | \bgithub_pat_\w+ | \bglpat-[\w-]+
    | \b(?:AKIA|ASIA)[A-Z0-9]{12,}                # AWS access key id
    | \bAIza[\w-]{20,} | \bya29\.                 # Google
    | \bxox[a-z]-[\w-]+ | \bhf_\w{16,} | \bnpm_\w{20,}
    | ://[^/\s:@]*:[^/\s@]+@                      # user:password@ in a URL
    """,
    re.VERBOSE,
)

# A word for a secret with something that can be its value after it: `x: y`, `x = y`, `x is y`,
# `x "y"`, or `x y1`. "Never commit secrets" has no value and stays.
_NAMED_VALUE = re.compile(
    r"""
      (?: passw(?:or)?d | passphrase | passcode | pwd | secret | token | credential | cookie
        | api[ _-]?key | (?:access|private|signing|encryption)[ _-]?key
        | authorization | _auth | auth_ | _key | _pass | _pat | _dsn )
      \w{0,40} ["'`\])]*
      (?: \s*(?:[:=]|=>|\bis\b)\s*\S | \s+["'`]\S | \s+(?=\S*[a-z])(?=\S*\d)\S{6,} )
    | \bbearer\s+\S
    | (?<!\S)--[\w-]{0,40}(?:pass|token|secret|key|auth|cookie|credential)[\w-]{0,40}[ =]+\S
    | (?<!\S)-u\s*\S+:\S | \bsshpass\b            # curl -u user:password
    # The Chinese words for password, passcode, token and key, then a value in ASCII.
    | (?:\u5bc6\u7801|\u53e3\u4ee4|\u4ee4\u724c|\u5bc6\u94a5)[^!-~]{0,6}[!-~]{4,}
    """,
    re.VERBOSE | re.IGNORECASE,
)

# Session ids and timestamps look random and name almost every history file, so they are set aside
# before the search for random-looking runs. After a word such as `token` they are still withheld.
_IDENTIFIERS = re.compile(
    r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    + r"|\d{4}-\d{2}-\d{2}(?:T\d{2}[-:]\d{2}[-:]\d{2})?"
)
_UNBROKEN_RUN = re.compile(r"[A-Za-z0-9+=]{20,}")
_DASHED_RUN = re.compile(r"[\w+=-]{24,}", re.ASCII)


def screen(text: str) -> SafeText:
    """`text` with every line that looks like a credential replaced by `WITHHELD`."""
    kept: list[str] = []
    in_key_block = False
    for raw in text.splitlines():
        line = _visible(raw)
        in_key_block = in_key_block or "-----BEGIN" in line
        kept.append(WITHHELD if in_key_block or _holds_credential(line) else line)
        # A block with no end stays withheld to the end of the text.
        in_key_block = in_key_block and "-----END" not in line
    return SafeText("\n".join(kept))


# Control and invisible characters go first: they could split a token so that no pattern matches,
# drive the terminal the report is printed on, or (a lone surrogate) fail to encode.
def _visible(line: str) -> str:
    return "".join(c for c in line if c == "\t" or not unicodedata.category(c).startswith("C"))


def _holds_credential(line: str) -> bool:
    if _KNOWN_SHAPES.search(line) or _NAMED_VALUE.search(line):
        return True
    rest = _IDENTIFIERS.sub(" ", line)
    return any(_mixes(run.group(), "aA", "0") for run in _UNBROKEN_RUN.finditer(rest)) or any(
        _mixes(run.group(), "a", "A", "0") for run in _DASHED_RUN.finditer(rest)
    )


# Whether `run` has a character of every kind: "a" lower case, "A" upper case, "aA" a letter, "0" a digit.
def _mixes(run: str, *kinds: str) -> bool:
    tests = {"a": str.islower, "A": str.isupper, "aA": str.isalpha, "0": str.isdigit}
    return all(any(tests[kind](c) for c in run) for kind in kinds)
