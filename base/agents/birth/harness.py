from __future__ import annotations

import subprocess
from collections.abc import Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, Protocol

from base.agents.birth.harness_cli_login import (
    HARNESS_BINARIES,
    CliRunner,
    LoginEvidence,
    cli_environment,
    cli_login,
    iso_timestamp,
)
from base.agents.birth.harness_credentials import (
    ANTIGRAVITY_SESSION_FILE,
    credential_value_present,
    nested_credential,
    read_credential_json,
)
from base.agents.birth.harness_model_probe import ModelProber, probe_cli_models
from base.agents.model.harness_models import CatalogProbeResult
from base.api_contracts.agent_contract import (
    LAUNCHABLE_HARNESSES,
    AgentNotFound,
    ForkHarnessMismatch,
    Harness,
    HarnessAdapterKind,
    HarnessNotLaunchable,
    HarnessStatus,
    ProbedHarnessModel,
    coerce_harness,
    harness_adapter_facts,
    harness_capabilities,
    parse_spawner_agent_id,
)
from base.host.boundary.json_values import is_object_dict
from base.host.env.harness_binaries import (
    HARNESS_BIN_DIRS,
    locate_harness_binary,
    resolve_user_home,
)


class HarnessProbe(NamedTuple):
    harness: Harness
    status: HarnessStatus
    reason: str
    binary: str | None = None
    on_path: bool = False
    models: tuple[ProbedHarnessModel, ...] = ()


# meiva:note
# Install directories a user-level CLI lands in even when the process PATH is
# trimmed. Agents start without the interactive shell profile, so a missing PATH
# entry alone is not proof that the harness is absent.
# meiva:link base/agents/docs/harness/harness.md


# meiva:note
# Birth is the last moment this choice is cheap to refuse: a value no launcher
# can start would leave an agent that cannot run until someone switches it onto
# another loop, and only a force terminate could end it otherwise. A fork inherits its source's harness, so a source that never got a
# launcher is refused by the same rule instead of copying the dead value.
# meiva:link base/agents/docs/harness/harness.md
def _require_launchable(
    harness: Harness, fork_from: int | None, launchable: Collection[Harness]
) -> Harness:
    if harness in launchable:
        return harness
    allowed = ", ".join(sorted(item.value for item in launchable))
    if fork_from is None:
        raise HarnessNotLaunchable(
            f"harness {harness.value!r} has no launcher yet: nothing in this release can run "
            f"an agent on it, so the row could never run. "
            f"Spawn on one of {allowed} instead"
        )
    raise HarnessNotLaunchable(
        f"cannot fork agent {fork_from}: it was born on harness {harness.value!r}, which has "
        f"no launcher yet, and a fork keeps its source's harness, so the child could never "
        f"run either. Fork an agent on one of {allowed}, or spawn a new one"
    )


def _refuse_unforkable_source(
    source: Harness, fork_from: int, *, source_machine: object, target_machine: str | None
) -> None:
    if not harness_capabilities(source).can_fork:
        raise ForkHarnessMismatch(
            f"cannot fork agent {fork_from}: it runs on {source.value!r}, and agy has no supported "
            f"fork entry (the in-process RPC `ForkConversation` is not a public interface, and a "
            f"fork made through it gets no cache hit). Spawn a new agent with "
            f"config_overlay={{'harness': {source.value!r}}} instead."
        )
    if (
        harness_adapter_facts(source).kind is HarnessAdapterKind.EXTERNAL_CLI
        and target_machine is not None
        and source_machine != target_machine
    ):
        raise ForkHarnessMismatch(
            f"cannot fork agent {fork_from} onto machine {target_machine!r}: it runs on external "
            f"harness {source.value!r} on machine {source_machine!r}, and the CLI session a fork "
            f"clones is a local file there. Fork it on its own machine ({source_machine!r}), or "
            f"spawn a new agent with config_overlay={{'harness': {source.value!r}}} on "
            f"{target_machine!r}."
        )


class _BirthCursor(Protocol):
    def execute(self, query: str, params: tuple[object, ...], /) -> object: ...

    def fetchone(self) -> tuple[object, ...] | None: ...


# meiva:note
# A fork keeps its source's harness. A native meiva fork copies the checkpointed
# conversation; a Claude Code or Codex fork clones the CLI session on the machine
# the source runs on (`base/lm/harness/docs/fork.md`), so it needs the target on
# that same machine, because the CLI keeps its transcript in a local directory. A
# fork across harnesses is refused: the transcripts are different formats. Antigravity
# has no supported fork entry. This check runs inside the birth transaction (and
# prechecks) so any caller that skipped client-side validation still fails fast.
# meiva:link base/agents/docs/harness/harness.md
def resolve_birth_harness(
    cur: _BirthCursor,
    requested: str | Harness | None,
    fork_from: int | None,
    *,
    launchable: Collection[Harness] = LAUNCHABLE_HARNESSES,
    spawner: str | None = None,
    machine: str | None = None,
) -> str:
    if fork_from is None:
        if (
            requested is None
            and spawner
            and (parent_id := parse_spawner_agent_id(spawner)) is not None
        ):
            cur.execute("SELECT harness FROM agents_meta WHERE id = %s", (parent_id,))
            p_row = cur.fetchone()
            if p_row is not None and isinstance(p_row[0], str):
                requested = p_row[0]
        return _require_launchable(coerce_harness(requested), fork_from, launchable).value
    cur.execute("SELECT harness, machine FROM agents_meta WHERE id = %s", (fork_from,))
    row = cur.fetchone()
    if row is None:
        raise AgentNotFound(f"fork source agent {fork_from} does not exist")
    source_value, source_machine = row
    source = Harness(source_value)
    if requested is not None:
        requested_harness = coerce_harness(requested)
        if requested_harness is not source:
            raise ForkHarnessMismatch(
                f"cannot fork agent {fork_from} onto harness {requested_harness.value!r}: the "
                f"source runs on {source.value!r}, and a fork keeps its "
                f"source's harness. A fork inherits the source's conversation, which only its own harness "
                f"can read. Spawn a new agent with config_overlay={{'harness': {requested_harness.value!r}}} instead of "
                f"forking onto it, or restart the source onto that harness first and fork it "
                f"there."
            )
    if source not in launchable:
        _require_launchable(source, fork_from, launchable)
    _refuse_unforkable_source(
        source, fork_from, source_machine=source_machine, target_machine=machine
    )
    return _require_launchable(source, fork_from, launchable).value


def _epoch_ms(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


# meiva:note
# A credential store answers the login question only as far as it can be read. A
# token it holds is evidence; an account name it remembers is not, because that
# record outlives the login: an ubuntu machine kept `oauthAccount` in
# `~/.claude.json` while `claude auth status` reported `loggedIn: false`, and the
# probe called it available. Where the store records an expiry, the one that
# decides is the deadline of a credential that cannot renew itself; a past
# access-token expiry only schedules a refresh, so reading it as a logout would
# mark an idle machine unavailable. `_session_deadline` takes such a deadline and
# `_renewable_credential` reports a renewable one as the age of the stored token.
# meiva:link base/agents/docs/harness/harness.md
def _session_deadline(deadline: datetime | None, *, where: str, now: datetime) -> LoginEvidence:
    if deadline is None:
        return LoginEvidence(
            signed_in=True, detail=f"a token is stored in {where}, which records no expiry for it"
        )
    if deadline <= now:
        return LoginEvidence(
            signed_in=False, detail=f"the credentials in {where} expired at {deadline.isoformat()}"
        )
    return LoginEvidence(
        signed_in=True, detail=f"the credentials in {where} are valid until {deadline.isoformat()}"
    )


def _renewable_credential(
    deadline: datetime | None, *, where: str, credential: str
) -> LoginEvidence:
    if deadline is None:
        return LoginEvidence(signed_in=True, detail=f"a token is stored in {where}")
    return LoginEvidence(
        signed_in=True,
        detail=f"a token is stored in {where}; its {credential} runs out at "
        f"{deadline.isoformat()} and is renewed on use",
    )


def _claude_credentials(record: object, *, now: datetime) -> LoginEvidence:
    where = "~/.claude/.credentials.json"
    oauth = nested_credential(record, "claudeAiOauth")
    if oauth is None:
        return LoginEvidence(signed_in=None, detail=f"{where} is unreadable")
    if not credential_value_present(oauth, "accessToken") and not credential_value_present(
        oauth, "refreshToken"
    ):
        return LoginEvidence(signed_in=False, detail=f"{where} holds no token")
    if credential_value_present(oauth, "refreshToken"):
        return _session_deadline(
            _epoch_ms(oauth.get("refreshTokenExpiresAt")), where=where, now=now
        )
    return _session_deadline(_epoch_ms(oauth.get("expiresAt")), where=where, now=now)


# meiva:note
# This row reports one thing: a token set that `~/.claude/.credentials.json`
# stores and whose refresh token has not expired. An account named in
# `~/.claude.json` is not that evidence — the record outlives the login — so on its
# own it reads `unknown`, as does a missing or unreadable store.
# meiva:link base/agents/docs/harness/harness.md
def _claude_code_login(home: Path, *, now: datetime, environ: Mapping[str, str]) -> LoginEvidence:
    config_dir = environ.get("CLAUDE_CONFIG_DIR")
    claude_dir = Path(config_dir) if config_dir else home / ".claude"
    credentials = claude_dir / ".credentials.json"
    if credentials.is_file():
        return _claude_credentials(read_credential_json(credentials), now=now)
    claude_json = (claude_dir / ".claude.json") if config_dir else (home / ".claude.json")
    account = read_credential_json(claude_json)
    if credential_value_present(account, "oauthAccount"):
        return LoginEvidence(
            signed_in=None,
            detail="~/.claude.json names the account that signed in but stores no token, and "
            "that record outlives the login",
        )
    if claude_json.is_file():
        return LoginEvidence(signed_in=False, detail="~/.claude.json records no signed-in account")
    return LoginEvidence(signed_in=None, detail="no Claude Code configuration found")


# meiva:note
# This row reports a token set stored in `~/.codex/auth.json`. The file records no
# expiry for it — the access token is renewed from the refresh token, and
# `last_refresh` says when that last happened — and no threshold on that age would
# be more than a guess, so the token set is the evidence and the reason carries the
# age. A missing or unreadable file reads `unknown`; a file holding no token reads
# `unavailable`.
# meiva:link base/agents/docs/harness/harness.md
def _codex_login(home: Path, *, environ: Mapping[str, str]) -> LoginEvidence:
    codex_dir_env = environ.get("CODEX_HOME")
    where = f"{codex_dir_env}/auth.json" if codex_dir_env else "~/.codex/auth.json"
    auth = (Path(codex_dir_env) if codex_dir_env else home / ".codex") / "auth.json"
    if not auth.is_file():
        return LoginEvidence(signed_in=None, detail=f"no {where}")
    record = read_credential_json(auth)
    if not is_object_dict(record):
        return LoginEvidence(signed_in=None, detail=f"{where} is unreadable")
    data = record
    if credential_value_present(data, "OPENAI_API_KEY"):
        return LoginEvidence(signed_in=True, detail=f"an API key is stored in {where}")
    tokens = nested_credential(data, "tokens")
    holds_token = credential_value_present(tokens, "access_token") or credential_value_present(
        tokens, "refresh_token"
    )
    if tokens is None or not holds_token:
        return LoginEvidence(signed_in=False, detail=f"{where} holds no credentials")
    refreshed = data.get("last_refresh")
    age = f", last refreshed {refreshed}" if isinstance(refreshed, str) else ""
    return LoginEvidence(signed_in=True, detail=f"a ChatGPT token set is stored in {where}{age}")


# meiva:note
# The CLI keeps its session in its own directory. `~/.gemini/jetski-standalone-oauth-token`
# is written by the IDE, not by the CLI, and the CLI does not read it: on a machine
# holding only that file and a fresh token, `agy -p` still answered "authentication
# required". Reading it would report that machine available, so the probe asks for the
# CLI's own file and nothing else.
# meiva:link base/agents/docs/harness/harness.md
def _antigravity_session(record: object, where: str) -> LoginEvidence:
    token = nested_credential(record, "token")
    if token is None:
        return LoginEvidence(signed_in=None, detail=f"{where} is unreadable")
    if not credential_value_present(token, "access_token"):
        return LoginEvidence(signed_in=False, detail=f"{where} holds no access token")
    return _renewable_credential(
        iso_timestamp(token.get("expiry")), where=where, credential="access token"
    )


# meiva:note
# This row reports the session file its CLI wrote, and nothing else on the machine: an
# IDE login is a different credential. A readable file holding an access token is
# `available`, and its expiry is reported as age — the CLI renews from the refresh
# token, so a past access expiry is not a logout. No file, or one that cannot be read,
# is `unknown`.
# meiva:link base/agents/docs/harness/harness.md
def _antigravity_login(home: Path) -> LoginEvidence:
    token_file = home / ANTIGRAVITY_SESSION_FILE
    if token_file.is_file():
        return _antigravity_session(
            read_credential_json(token_file), f"~/{ANTIGRAVITY_SESSION_FILE}"
        )
    return LoginEvidence(
        signed_in=None, detail=f"no Antigravity session file found at ~/{ANTIGRAVITY_SESSION_FILE}"
    )


# meiva:note
# The harnesses whose stored credential can answer when their CLI does not. Which check runs is
# a `match` rather than a table because only some of them decide an expiry, and those need the
# caller's instant: a table would force every entry to accept one it does not use.
_LOGIN_CHECKED = frozenset({Harness.CLAUDE_CODE, Harness.CODEX, Harness.ANTIGRAVITY})
_EXTERNAL_HARNESSES = tuple(
    harness
    for harness in Harness
    if harness_adapter_facts(harness).kind is HarnessAdapterKind.EXTERNAL_CLI
)


def _stored_login(
    harness: Harness, home: Path, *, now: datetime, environ: Mapping[str, str]
) -> LoginEvidence:
    match harness:
        case Harness.CLAUDE_CODE:
            return _claude_code_login(home, now=now, environ=environ)
        case Harness.CODEX:
            return _codex_login(home, environ=environ)
        case Harness.ANTIGRAVITY:
            return _antigravity_login(home)
        case Harness.MEIVA:
            raise AssertionError("the built-in runtime has no stored credential to read")


_UNPROBED = set(_EXTERNAL_HARNESSES) - set(HARNESS_BINARIES) - _LOGIN_CHECKED
if _UNPROBED:
    raise RuntimeError(
        "harnesses missing a binary or login probe entry: "
        f"{sorted(item.value for item in _UNPROBED)}"
    )


# meiva:note
# The variables a harness CLI reads its own credential from. The launcher passes the configured one
# through (`base/lm/harness/claude/auth.py:build_env`), but the probe runs the CLI under
# `child_env`, which blanks every credential — so a CLI that answers "no login" while one of these
# is set in this process has answered a different question from the one the launch faces. Reading
# that answer as "signed out" is a claim the probe cannot support; it reports `unknown` instead
# (#6150: a claude_code agent ran a real turn with a key this probe had already declared absent).
# Each CLI is judged only by the variables it reads: a Claude token says nothing about a codex login.
_CREDENTIAL_ENV_NAMES: dict[Harness, tuple[str, ...]] = {
    Harness.CLAUDE_CODE: ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"),
    Harness.CODEX: ("OPENAI_API_KEY",),
    Harness.ANTIGRAVITY: (),
}


# meiva:note
# Which answer decides the row. A CLI that says "no login" while this process holds a credential the
# probe stripped has described the probe's environment, not the launcher's: `unknown` is the honest
# answer, `available` would be a claim nobody verified, and `unavailable` is what the row used to
# say. Otherwise the CLI's own answer wins, and the stored credential is read only when it had none.
def _login_evidence(
    harness: Harness,
    cli_evidence: LoginEvidence,
    withheld: Sequence[str],
    *,
    home: Path,
    now: datetime,
    environ: Mapping[str, str],
) -> LoginEvidence:
    if cli_evidence.signed_in is False and withheld:
        names = ", ".join(withheld)
        return LoginEvidence(
            signed_in=None,
            detail=f"{names} is set in this process but the CLI probe does not see it, and "
            f"{cli_evidence.detail}",
        )
    return (
        _stored_login(harness, home, now=now, environ=environ)
        if cli_evidence.signed_in is None
        else cli_evidence
    )


def _withheld_credentials(
    harness: Harness, environ: Mapping[str, str], probe_environment: Mapping[str, str]
) -> tuple[str, ...]:
    return tuple(
        name
        for name in _CREDENTIAL_ENV_NAMES[harness]
        if environ.get(name) and not probe_environment.get(name)
    )


def _resolved_probe_home(home: Path | None, environ: Mapping[str, str]) -> Path:
    if home is not None:
        return home
    env_home = environ.get("HOME")
    if env_home:
        return Path(env_home)
    return resolve_user_home(None)


def _probe_catalog_and_account(
    harness: Harness,
    path: str,
    *,
    home: Path,
    env: Mapping[str, str],
    cli_evidence: LoginEvidence,
    model_prober: ModelProber,
) -> CatalogProbeResult:
    if (
        harness is Harness.ANTIGRAVITY
        and cli_evidence.cli_stdout is None
        and model_prober is probe_cli_models
    ):
        return CatalogProbeResult(error=cli_evidence.detail)
    return model_prober(
        harness,
        path,
        home=home,
        environment=env,
        agy_stdout=cli_evidence.cli_stdout,
    )


def _signed_in_probe_row(
    harness: Harness,
    binary: str,
    path: str,
    *,
    on_path: bool,
    installed: str,
    evidence: LoginEvidence,
    probed: CatalogProbeResult,
) -> HarnessProbe:
    if probed.signed_in is False:
        detail = (probed.error or "login credentials are invalid").rstrip(".")
        return HarnessProbe(
            harness,
            "unavailable",
            f"{installed}; not signed in: {detail}. Run {binary} once and sign in",
            path,
            on_path,
        )
    if probed.models:
        return HarnessProbe(
            harness,
            "available",
            f"{installed}; {evidence.detail}",
            path,
            on_path,
            models=probed.models,
        )
    failure = probed.error or "no models returned"
    return HarnessProbe(
        harness,
        "unknown",
        f"{installed}; {evidence.detail}, but model catalogue probe failed: {failure}",
        path,
        on_path,
    )


def _probe_external(
    harness: Harness,
    home: Path,
    path_env: str | None,
    bin_dirs: Sequence[str],
    *,
    now: datetime,
    environ: Mapping[str, str],
    cli_runner: CliRunner = subprocess.run,
    model_prober: ModelProber = probe_cli_models,
) -> HarnessProbe:
    binary = HARNESS_BINARIES[harness]
    path, on_path = locate_harness_binary(binary, home=home, path_env=path_env, bin_dirs=bin_dirs)
    if path is None:
        searched = ", ".join(
            entry if Path(entry).is_absolute() else f"~/{entry}" for entry in bin_dirs
        )
        return HarnessProbe(
            harness, "unavailable", f"the {binary} command was not found on PATH or in {searched}"
        )
    installed = f"installed at {path}" if on_path else f"installed at {path} (not on PATH)"
    env = cli_environment(harness, environ, home=home, path_env=path_env)
    withheld = _withheld_credentials(harness, environ, env)
    cli_evidence = cli_login(harness, path, runner=cli_runner, environment=env, now=now)
    evidence = _login_evidence(harness, cli_evidence, withheld, home=home, now=now, environ=environ)
    if evidence.signed_in is True:
        probed = _probe_catalog_and_account(
            harness,
            path,
            home=home,
            env=env,
            cli_evidence=cli_evidence,
            model_prober=model_prober,
        )
        return _signed_in_probe_row(
            harness,
            binary,
            path,
            on_path=on_path,
            installed=installed,
            evidence=evidence,
            probed=probed,
        )
    if evidence.signed_in is False:
        return HarnessProbe(
            harness,
            "unavailable",
            f"{installed}; not signed in: {evidence.detail}. Run {binary} once and sign in",
            path,
            on_path,
        )
    return HarnessProbe(
        harness,
        "unknown",
        f"{installed}; login state unknown: {evidence.detail}. "
        f"Run {binary} once in a terminal to confirm it is signed in",
        path,
        on_path,
    )


# meiva:note
# The probe asks each CLI and falls back to the stored credential only when the CLI cannot
# answer; neither path starts a session or spends model quota, and a sign-in or model
# catalogue it cannot prove stays `unknown` rather than being guessed either way.
# meiva:link base/agents/docs/harness/harness.md
def probe_local_harnesses(
    home: Path | None = None,
    path_env: str | None = None,
    bin_dirs: Sequence[str] | None = None,
    *,
    now: datetime,
    environ: Mapping[str, str],
    cli_runner: CliRunner = subprocess.run,
    model_prober: ModelProber = probe_cli_models,
) -> list[HarnessProbe]:
    resolved_home = _resolved_probe_home(home, environ)
    resolved_path_env = environ.get("PATH") if path_env is None else path_env
    resolved_bin_dirs = HARNESS_BIN_DIRS if bin_dirs is None else bin_dirs
    external = list(_EXTERNAL_HARNESSES)
    with ThreadPoolExecutor(max_workers=len(external)) as pool:
        futures = {
            harness: pool.submit(
                _probe_external,
                harness,
                resolved_home,
                resolved_path_env,
                resolved_bin_dirs,
                now=now,
                environ=environ,
                cli_runner=cli_runner,
                model_prober=model_prober,
            )
            for harness in external
        }
        probed_external = {harness: future.result() for harness, future in futures.items()}
    return [
        HarnessProbe(harness, "available", "built-in runtime; needs no external CLI or login")
        if harness_adapter_facts(harness).kind is HarnessAdapterKind.BUILT_IN
        else probed_external[harness]
        for harness in Harness
    ]
