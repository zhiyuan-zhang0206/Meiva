from __future__ import annotations

from collections.abc import Mapping

from base.host.env.agent_env import session_child_env_keys

# meiva:link base/lm/harness/claude/docs/claude.md
SECRET_ENV_NAMES: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
)


# meiva:note
# The child environment is an allowlist, and the SDK does not let us express it as one:
# it spawns the CLI with `{**os.environ, **options.env}`, so a key this mapping omits is
# simply filled back in from the parent. Every key the host carries and the allowlist
# does not name is therefore set to the empty string here — the session sees
# `session_child_env_keys()` and nothing else (#5512: the host's own OPENAI_API_KEY rode
# into a claude session's Bash tool on a machine whose supervisor was started from a
# shell carrying `~/.meiva/.env`).
#
# "Unset" is an empty value for this CLI, which is why the credential variables stay
# blanked rather than dropped: a caller that exports a key or token must not silently
# move the session off the CLI's own default login. Meiva supplies no Claude credential;
# the CLI signs in through the same default login a person gets in a terminal.
#
# What the caller hands in still rides when it is on the allowlist (the host SDK socket,
# the runner's home); dropping those left every shell the CLI spawned without an
# identity — a live turn read `meiva.self.AGENT_ID` as `None` inside its own Bash tool.
# meiva:link base/lm/harness/claude/docs/claude.md
def build_env(
    environ: Mapping[str, str],
    *,
    host: Mapping[str, str],
) -> dict[str, str]:
    allowed = session_child_env_keys()
    env = {key: "" for key in host if key not in allowed}
    env.update({key: value for key, value in environ.items() if key in allowed})
    env.update(dict.fromkeys(SECRET_ENV_NAMES, ""))
    return env
