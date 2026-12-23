from __future__ import annotations

from meiva_meta_harness.host.git.gitenv import git_env


def test_overrides_an_inherited_ssh_command() -> None:
    env = git_env(
        {
            "GIT_SSH_COMMAND": "ssh -i /tmp/inherited-key",
            "GIT_TERMINAL_PROMPT": "1",
        }
    )
    assert env["GIT_SSH_COMMAND"].startswith("ssh -o BatchMode=yes")
    assert env["GIT_TERMINAL_PROMPT"] == "0"
