# meiva:note
# base/log — what a record may carry (task #5993).
#
# Two kinds of evidence, and both are needed: the pure rule, so a regression names the exact
# string that changed, and one run through a real process's own file sink, because the rule is
# worthless if the seam that opens the sink never installs it.
#
# The child logs four shapes and the sink must show two of them masked and two untouched: a
# redaction that also ate `token_count=3` would pass every "no secret in the file" assertion while
# destroying the line a later reader needs.

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from base.log.secret_text import redact_text
from base.paths import logs_dir

_CHILD = Path(__file__).with_name("redaction_child.py")
_OWN_SINK_CHILD = Path(__file__).with_name("own_sink_child.py")


def test_a_url_password_is_masked_and_the_rest_of_the_line_survives() -> None:
    line = 'export MEIVA_DB_URL="postgresql://meiva_g0_runner:fixture-pw@10.1.2.3:6433/meiva_main"'

    assert redact_text(line) == (
        'export MEIVA_DB_URL="postgresql://meiva_g0_runner:***@10.1.2.3:6433/meiva_main"'
    )


def test_a_secret_named_value_in_a_serialized_mapping_is_masked() -> None:
    dump = '{"api":{"gateway":"0e03","token":"fixture-pw"},"bundle":"055e","token_count":3}'

    assert redact_text(dump) == (
        '{"api":{"gateway":"0e03","token":"***"},"bundle":"055e","token_count":3}'
    )


# meiva:note
# The asymmetry that sets rule three's edges: masking one more non-secret costs a little
# readability, missing one real password costs an irreversible leak. So the key shape is fixed to
# upper-case-and-a-secret-suffix, and these three keep every byte.
@pytest.mark.parametrize(
    ("line", "masked"),
    [
        ("export MEIVA_API_TOKEN=fixture-assignment", "export MEIVA_API_TOKEN=***"),
        ('DB_PASSWORD="fixture-quoted"', 'DB_PASSWORD="***"'),
        ("API_SECRET: fixture-colon then text", "API_SECRET: *** then text"),
        ("MEIVA_DB_PASSWORD='fixture-single'", "MEIVA_DB_PASSWORD='***'"),
        ("OPENAI_API_KEY=fixture-key", "OPENAI_API_KEY=***"),
        ('apiKey: "quoted fixture"', 'apiKey: "***"'),
        ("{'CODEX_API_KEY': 'fixture-key'}", "{'CODEX_API_KEY': '***'}"),
        (
            "Authorization: Bearer canary-fake-bearer-token-998877",
            "Authorization: Bearer ***",
        ),
        (
            "headers={'Authorization': 'Bearer canary-fake-bearer-token-998877'}",
            "headers={'Authorization': 'Bearer ***'}",
        ),
        (
            '{"Authorization": "Bearer canary-fake-bearer-token-998877"}',
            '{"Authorization": "***"}',
        ),
    ],
)
def test_an_environment_assignment_keeps_its_key_and_loses_its_value(
    line: str, masked: str
) -> None:
    assert redact_text(line) == masked, (
        "redact_text must mask credential assignments and Authorization Bearer tokens while "
        "keeping the key prefix: on 2026-11-09 (task #6594) unguarded stderr logging exposed "
        "`Authorization: Bearer <token>` in child tool output; see base/log/secret_text.py."
    )


@pytest.mark.parametrize(
    "text",
    [
        "https://example.com/path?x=1",
        "token_count=3 tokenizer=bert token_expires_at=soon",
        "PASSWORD_POLICY=strict",
        "TOKENIZER_PATH=/x",
        "cache_key=diagnostic-id",
        "[mcp-oauth] open authorization URL: https://issuer.test/auth",
        "authorization callback missing 'code'",
        "a line with no credential at all",
    ],
)
def test_a_text_without_a_credential_is_returned_unchanged(text: str) -> None:
    assert redact_text(text) is text, (
        "redact_text must return non-credential lines (including non-Bearer authorization prose) "
        "unchanged without copying: over-broad matching destroys OAuth/callback diagnostics "
        "(2026-11-09, task #6594); see base/log/secret_text.py."
    )


# meiva:note
# Synthetic credentials, built here so no credential-shaped literal sits in the source for a secret
# scanner to report: each is a real prefix and a body long enough for its shape rule, made of one
# repeated fixture word.
_FAKE = "fixture-FAKE0"


def _fake(prefix: str, length: int, word: str = _FAKE) -> str:
    return prefix + (word * (length // len(word) + 1))[:length]


_OAUTH = _fake("sk-ant-oat01-", 95)
_REFRESH = _fake("sk-ant-ort01-", 95)
_ANTHROPIC_KEY = _fake("sk-ant-api03-", 95)
_OPENAI_PROJECT = _fake("sk-proj-", 156)
_DEEPSEEK = _fake("sk-", 32, word="0123456789abcdef")
_GITHUB = _fake("ghp_", 36, word="fixtureFAKE0x")
_SLACK = _fake("xoxb-", 50, word="1234-fixtureFAKE")
_GOOGLE = _fake("AIza", 35)
_JWT = ".".join((_fake("eyJ", 30), _fake("eyJ", 60), _fake("", 43)))
_AWS_ID = "AKIA" + "FIXTUREFAKE00000"
_AWS_SECRET = _fake("", 40, word="fixture/FAKE+")


# meiva:note
# 2026-12-18: an agent ran `launchctl print` and its exec output, persisted as a Chat work item,
# carried a Claude OAuth token in `"KEY" => "value"` form. The assignment rule read `=>` as `=` and
# masked `>`. Each secret line keeps its key and quoting; `PATH` and `MEIVA_HOME` keep every byte.
def test_a_launchctl_print_environment_block_loses_every_credential() -> None:
    block = "\n".join(
        (
            "gui/501/com.meiva.host = {",
            "\tenvironment = {",
            f'\t\t"CLAUDE_CODE_OAUTH_TOKEN" => "{_OAUTH}"',
            f"\t\tANTHROPIC_API_KEY => {_FAKE}",
            f'\t\t"PROVIDER_CREDENTIAL" => "{_OPENAI_PROJECT}"',
            '\t\t"PATH" => "/usr/bin:/bin:/usr/sbin"',
            "\t\tMEIVA_HOME => /Users/fixture/.meiva",
            "\t}",
            "}",
        )
    )

    assert redact_text(block) == "\n".join(
        (
            "gui/501/com.meiva.host = {",
            "\tenvironment = {",
            '\t\t"CLAUDE_CODE_OAUTH_TOKEN" => "***"',
            "\t\tANTHROPIC_API_KEY => ***",
            '\t\t"PROVIDER_CREDENTIAL" => "sk-proj-***"',
            '\t\t"PATH" => "/usr/bin:/bin:/usr/sbin"',
            "\t\tMEIVA_HOME => /Users/fixture/.meiva",
            "\t}",
            "}",
        )
    ), "`=>` must be read as one separator: see the 2026-12-18 note in base/log/secret_text.py"


def test_a_launch_agent_plist_loses_its_secret_strings() -> None:
    plist = (
        "<key>EnvironmentVariables</key>\n<dict>\n"
        f"\t<key>CLAUDE_CODE_OAUTH_TOKEN</key>\n\t<string>{_FAKE}</string>\n"
        f"\t<key>DB_PASSWORD</key><string>{_FAKE}</string>\n"
        "\t<key>MEIVA_HOME</key>\n\t<string>/Users/fixture/.meiva</string>\n"
        "</dict>"
    )

    assert redact_text(plist) == (
        "<key>EnvironmentVariables</key>\n<dict>\n"
        "\t<key>CLAUDE_CODE_OAUTH_TOKEN</key>\n\t<string>***</string>\n"
        "\t<key>DB_PASSWORD</key><string>***</string>\n"
        "\t<key>MEIVA_HOME</key>\n\t<string>/Users/fixture/.meiva</string>\n"
        "</dict>"
    )


# meiva:note
# `env` output: a secret-named key loses its value whatever it holds, and a value with a provider's
# prefix loses its body under any key. A commit SHA under a key the name rule does not know stays.
def test_env_output_masks_by_name_and_by_value_shape() -> None:
    sha = "3f786850e387550fdab836ed7e6dc881de23001b"
    env = "\n".join(
        (
            f"CLAUDE_CODE_OAUTH_TOKEN={_OAUTH}",
            f"DEEPSEEK_API_KEY={_DEEPSEEK}",
            f"export GH_TOKEN={_GITHUB}",
            f"PASSWORD={_FAKE}",
            f"LLM_ENDPOINT_CREDENTIAL={_DEEPSEEK}",
            f"SLACK_BOT={_SLACK}",
            f"MAPS={_GOOGLE}",
            f"GIT_COMMIT={sha}",
            "HOME=/Users/fixture",
        )
    )

    assert redact_text(env) == "\n".join(
        (
            "CLAUDE_CODE_OAUTH_TOKEN=***",
            "DEEPSEEK_API_KEY=***",
            "export GH_TOKEN=***",
            "PASSWORD=***",
            "LLM_ENDPOINT_CREDENTIAL=sk-***",
            "SLACK_BOT=xoxb-***",
            "MAPS=AIza***",
            f"GIT_COMMIT={sha}",
            "HOME=/Users/fixture",
        )
    )


# meiva:note
# A credentials file and an `aws sts` answer read as JSON: camel-case secret names (`accessToken`,
# `SecretAccessKey`, `SessionToken`) are names, and an id beside them (`AccessKeyId`) stays.
def test_a_json_blob_loses_camel_case_and_shaped_secrets() -> None:
    blob = (
        f'{{"claudeAiOauth": {{"accessToken": "{_OAUTH}", "refreshToken": "{_REFRESH}", '
        '"expiresAt": 1765000000000}, '
        f'"id": "{_JWT}", "AccessKeyId": "{_AWS_ID}", '
        f'"SecretAccessKey": "{_AWS_SECRET}", "SessionToken": "{_FAKE}"}}'
    )

    assert redact_text(blob) == (
        '{"claudeAiOauth": {"accessToken": "***", "refreshToken": "***", '
        '"expiresAt": 1765000000000}, '
        f'"id": "eyJ***", "AccessKeyId": "{_AWS_ID}", '
        '"SecretAccessKey": "***", "SessionToken": "***"}'
    )


# meiva:note
# A key pasted into chat prose has no key name around it. The CJK prose is `\u` escapes (the repo
# is English-only source): a word boundary that counted CJK as a word character would let a key
# written straight after it through.
@pytest.mark.parametrize(
    ("text", "masked"),
    [
        (
            f"here is my key {_ANTHROPIC_KEY} use it for the deploy",
            "here is my key sk-ant-api03-*** use it for the deploy",
        ),
        (f"\u6211\u7684key\u662f{_ANTHROPIC_KEY}", "\u6211\u7684key\u662fsk-ant-api03-***"),
        (f"\u8bbe\u7f6eOPENAI_API_KEY={_FAKE}", "\u8bbe\u7f6eOPENAI_API_KEY=***"),
        (f"try ({_OPENAI_PROJECT}) or `{_DEEPSEEK}`", "try (sk-proj-***) or `sk-***`"),
        (f"the token is {_JWT}, it expires soon", "the token is eyJ***, it expires soon"),
        (f"creds {_AWS_ID},{_AWS_SECRET} from the CSV", "creds AKIA***,*** from the CSV"),
    ],
    ids=["prose", "after-cjk", "assignment-after-cjk", "punctuated", "jwt", "aws-pair"],
)
def test_a_credential_pasted_in_prose_loses_its_body(text: str, masked: str) -> None:
    assert redact_text(text) == masked


# meiva:note
# Hashes and ids are the evidence a reader needs, and they have neither a provider prefix nor a
# secret name: a git SHA, a sha256 digest, an npm integrity string, UUIDs, an access key id alone,
# a short placeholder in a doc, and words that start with `sk-`.
@pytest.mark.parametrize(
    "text",
    [
        "commit 3f786850e387550fdab836ed7e6dc881de23001b on main",
        "sha256:2c26b46b68ffc68ff99b453c1d30413413422d706483bfa0f98a5e886266e7ae",
        "integrity sha512-" + "A" * 86 + "==",
        "agent 0190a000-0000-7000-8000-000000009040 and 123e4567-e89b-12d3-a456-426614174000",
        f"access key id {_AWS_ID} rotated",
        "set it to sk-ant-oat01-... from `claude setup-token`",
        "pip install sk-learn-extras; ask-for-review",
    ],
)
def test_hashes_ids_and_placeholders_are_returned_unchanged(text: str) -> None:
    assert redact_text(text) is text


# meiva:note
# The composition: a fresh process that opens its own file sink must write masked records and keep
# the two lines that carry no credential byte-identical.
def test_a_process_writes_masked_records_to_its_own_file(tmp_path: Path) -> None:
    subprocess.run(  # noqa: S603
        [sys.executable, str(_CHILD), str(tmp_path)], check=True, timeout=120
    )

    written = (logs_dir(home=tmp_path) / "agent-7.log").read_text()
    messages = [json.loads(line)["record"]["message"] for line in written.splitlines()]

    assert "fixture-value-url" not in written
    assert "fixture-value-dump" not in written
    assert "fixture-value-mapping" not in written
    assert "fixture-value-argument" not in written
    assert "fixture-value-env" not in written
    # meiva:note
    # The identity the URL dials as is not the secret, and a reader diagnosing a failed dial needs
    # it: redaction stays narrow enough to keep it.
    assert "meiva_g0_runner:***@10.1.2.3:6433/meiva_main" in messages[0]
    assert messages[1].endswith('{"api":{"gateway":"0e03","token":"***"},"bundle":"055e"}')
    assert messages[2].endswith("MEIVA_API_TOKEN=***")
    assert messages[3].endswith("fetched https://example.com/path?x=1 in 12ms")
    assert messages[4].endswith("structured payload")
    assert '"token_count": 3' in written


# meiva:note
# The other half of the wiring: a unit that opens its own sink and never calls an `init_*`
# (`pty_sessions`, the MCP daemon) is covered because the patcher is installed at
# `add_sink`, the one funnel every sink passes through.
def test_a_process_that_opens_its_own_sink_is_masked_too(tmp_path: Path) -> None:
    target = tmp_path / "own-sink.log"
    subprocess.run(  # noqa: S603
        [sys.executable, str(_OWN_SINK_CHILD), str(target)], check=True, timeout=120
    )

    written = target.read_text()

    assert "fixture-value-sink" not in written
    assert "MEIVA_API_TOKEN=***" in written
    assert "runner:***@10.1.2.3:6433/db" in written
