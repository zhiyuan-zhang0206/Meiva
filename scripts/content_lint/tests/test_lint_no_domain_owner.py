"""Public entry contract for the repository domain-owner guardrail."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from scripts.content_lint import lint_no_domain_owner as gate

# Spelled in pieces so the gate scanning this test file never matches fixture builders.
_W = "owner"
_C = "Owner"
_U = "OWNER"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Use a real Git index for default scans without changing the checkout."""
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    return tmp_path


def _write(repo: Path, rel: str, content: str | bytes) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        _ = path.write_text(content, encoding="utf-8")


def _tok(template: str) -> str:
    return template.format(w=_W, c=_C, u=_U)


@pytest.mark.parametrize(
    ("template", "expected_match"),
    [
        ("from pkg import {w}_runtime\n", "{w}_runtime"),
        ("x = {w}_local\n", "{w}_local"),
        ("route = '/{w}-local/inbox'\n", "/{w}-local"),
        ("doc = '{w}-local.md'\n", "{w}-local"),
        ("item = f'{w}-live:1'\n", "{w}-live:"),
        ("item = f'{w}-prior:2'\n", "{w}-prior:"),
        ("item = f'{w}-doc:3'\n", "{w}-doc:"),
        ("sock = 'MEIVA_{u}_SDK_SOCKET'\n", "MEIVA_{u}_SDK_SOCKET"),
        ("sock = '{u}_SDK_SOCKET'\n", "{u}_SDK_SOCKET"),
        ("x = {w}_sdk\n", "{w}_sdk"),
        ("fn = node_{w}_client\n", "node_{w}_client"),
        ("class Call{c}: pass\n", "Call{c}"),
        ("call_{w}()\n", "call_{w}"),
        ("class {c}LocalWrites: pass\n", "{c}LocalWrites"),
        ("class {c}TurnExecutor: pass\n", "{c}TurnExecutor"),
        ("raise NotCurrent{c}Error()\n", "NotCurrent{c}Error"),
        ("raise Stale{c}RouteError()\n", "Stale{c}RouteError"),
        ("raise UnprovenFuture{c}Error()\n", "UnprovenFuture{c}Error"),
        ("class Live{c}Status: pass\n", "Live{c}Status"),
        ("scope = 'live_{w}_usage'\n", "live_{w}_usage"),
        ("scope = 'live_node_{w}s'\n", "live_node_{w}s"),
        ("kind = 'local_agent_{w}'\n", "local_agent_{w}"),
        ("kind = 'agent_{w}_peer'\n", "agent_{w}_peer"),
        ("payload = {{'{w}_model': None}}\n", "{w}_model"),
        ("sql = 'SELECT * FROM {w}_turns'\n", "{w}_turns"),
        ("sql = 'SELECT * FROM {w}_inbox'\n", "{w}_inbox"),
        ("sql = 'SELECT * FROM {w}_authority'\n", "{w}_authority"),
        ("col = '{w}_generation'\n", "{w}_generation"),
        ("flag = is_{w}\n", "is_{w}"),
        ("col = '{w}_node'\n", "{w}_node"),
        ("tbl = '{w}_schedule_definitions'\n", "{w}_schedule_definitions"),
        ("tbl = '{w}_agent_numbers'\n", "{w}_agent_numbers"),
        ("tbl = '{w}_remote_agent_numbers'\n", "{w}_remote_agent_numbers"),
        ("tbl = '{w}_native_admissions'\n", "{w}_native_admissions"),
        ("tbl = '{w}_agy_background'\n", "{w}_agy_background"),
        ("tbl = '{w}_questions'\n", "{w}_questions"),
        ("tbl = '{w}_llm_usage_ledger'\n", "{w}_llm_usage_ledger"),
        ("tbl = '{w}_runtime_overrides'\n", "{w}_runtime_overrides"),
        ("tbl = '{w}_interrupt_intents'\n", "{w}_interrupt_intents"),
        ("tbl = '{w}_provider_writer'\n", "{w}_provider_writer"),
        ("tbl = '{w}_resume_provider'\n", "{w}_resume_provider"),
        ("tbl = '{w}_chat_attachments'\n", "{w}_chat_attachments"),
        ("tbl = '{w}_agent_steps'\n", "{w}_agent_steps"),
        ("tbl = '{w}_prior_chat_messages'\n", "{w}_prior_chat_messages"),
        ("tbl = '{w}_directory_activity'\n", "{w}_directory_activity"),
        ("flag = '--{w}-url'\n", "--{w}-url"),
        ("flag = '--{w}-home'\n", "--{w}-home"),
        ("log('{c} turn failed')\n", "{c} turn"),
        ("doc = '{w}-turn.md'\n", "{w}-turn"),
        ("title = '{c}-local Chat'\n", "{c}-local"),
        ("msg = 'requires the {w} SDK'\n", "{w} SDK"),
        ("msg = 'the {w} daemon'\n", "{w} daemon"),
        ("msg = 'this {c} node'\n", "{c} node"),
        ("class Native{c}Prompt: pass\n", "Native{c}Prompt"),
        ("ctx.native_{w}_prompt\n", "native_{w}_prompt"),
        ("class {c}WorkOutput: pass\n", "{c}WorkOutput"),
        ("port = {w}_port\n", "{w}_port"),
        ("peer = {w}_peer\n", "{w}_peer"),
    ],
)
def test_banned_domain_owner_identifiers_are_reported(
    repo: Path, capsys: pytest.CaptureFixture[str], template: str, expected_match: str
) -> None:
    line = _tok(template)
    expected = _tok(expected_match)
    _write(repo, "services/example.py", f"clean = 1\n  {line}")
    assert gate.main(["services/example.py"], repo_root=repo) == 1
    output = capsys.readouterr()
    assert output.out == f"services/example.py:2: {expected} | {line.strip()}\n"
    assert "Domain `owner` identifier found" in output.err


@pytest.mark.parametrize(
    ("rel", "template"),
    [
        ("ui/web/src/schedules.ts", "const x = row.{w}_agent_id;\n"),
        ("base/api_contracts/schedules.py", "{w}_plugin: str | None\n"),
        ("base/telemetry/events/declarations/audit.py", "'{w}': runtime_{w}\n"),
        ("services/agent_runner/agent_host/invocation/example.py", "x = {w}_agent_id\n"),
    ],
)
def test_wire_and_ui_paths_ban_schedule_and_pg_owner_names(
    repo: Path, rel: str, template: str
) -> None:
    _write(repo, rel, _tok(template))
    assert gate.main([rel], repo_root=repo) == 1


@pytest.mark.parametrize(
    ("rel", "content"),
    [
        ("ui/web/src/dom.ts", "const doc = el.ownerDocument;\nconst f = useFoldOwner();\n"),
        ("ui/web/src/fade.ts", "const painted = paintedByOwner;\n"),
        ("base/paths/perms.py", "mode_desc = 'owner-only'\nowner_uid = st.st_uid\n"),
        (
            "base/cluster/authority/placement.py",
            'payload = {"owner": "mini"}\nplist = "io.meiva.host.ordinary.owner.plist"\n',
        ),
        (
            "base/cluster/dataplane/pg_admin.py",
            "auth = local_owner_authority(url, remote_plane=False, home=home)\n",
        ),
        (
            "meiva/schedules/api.py",
            "def create(owner_agent_id: int | None, owner_plugin: str | None) -> None: ...\n",
        ),
        ("agent/ownership/hosted.py", "sql = 'SELECT runtime_owner FROM agents_meta'\n"),
        ("base/sessions/session_owner.py", "class SessionOwner: pass\n"),
        ("base/history/link.md", _tok("see codex-{w}-turn-reconciliation.md\n")),
        ("base/locks/lease.py", "msg = 'the lock owner process exited'\n"),
        ("assets/data.bin", _tok("{w}_runtime\x00more").encode()),
        ("assets/invalid.bin", _tok("{w}_runtime").encode() + b"\xff\xfe"),
    ],
)
def test_legitimate_non_domain_exclusions_and_binaries_pass(
    repo: Path, capsys: pytest.CaptureFixture[str], rel: str, content: str | bytes
) -> None:
    _write(repo, rel, content)
    assert gate.main([rel], repo_root=repo) == 0
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("docs/decisions/runtime/history.md", 0),
        ("docs/history/2026-12-12/note.md", 0),
        ("docs/postmortems/incident.md", 0),
        ("docs/future/plan.md", 0),
        ("future/infra/plan.md", 0),
        ("migrations/2026/12/05/05/20261205T051025_init.sql", 0),
        ("deploy/lgtm/config/grafana/retired-alert-rules.json", 0),
        ("docs/decisions-extra/history.md", 1),
        ("docs/guide.md", 1),
    ],
)
def test_frozen_historical_and_migration_exclusions(repo: Path, rel: str, expected: int) -> None:
    _write(repo, rel, _tok("legacy {w}_runtime and /{w}-local\n"))
    assert gate.main([rel], repo_root=repo) == expected


def test_inline_opt_out_applies_only_to_its_own_line(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_a = _tok("{w}_local")
    bad_b = _tok("{w}_runtime")
    rel = "services/agent_runner/agent_host/invocation/host_runtime/host_db/tests/test_migration.py"
    _write(repo, rel, f"a = '{bad_a}'  # domain-owner-ok: legacy table\nb = '{bad_b}'\n")
    assert gate.main([rel], repo_root=repo) == 1
    assert capsys.readouterr().out == f"{rel}:2: {bad_b} | b = '{bad_b}'\n"
    _write(repo, rel, f"a = '{bad_a}'  # domain-owner-ok: legacy table\n")
    assert gate.main([rel], repo_root=repo) == 0
    assert capsys.readouterr() == ("", "")


def test_preceding_opt_out_covers_following_python_statement_only(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_a = _tok("{w}_turns")
    bad_b = _tok("{w}_inbox")
    bad_c = _tok("{w}_runtime")
    rel = "services/agent_runner/agent_host/invocation/host_runtime/host_db/tests/test_migration.py"
    _write(
        repo,
        rel,
        (
            "# domain-owner-ok: sqlite migration from legacy schema\n"
            "TABLES = (\n"
            f"    '{bad_a}',\n"
            f"    '{bad_b}',\n"
            ")\n"
            f"OTHER = '{bad_c}'\n"
        ),
    )
    assert gate.main([rel], repo_root=repo) == 1
    assert capsys.readouterr().out == f"{rel}:6: {bad_c} | OTHER = '{bad_c}'\n"


def test_markers_outside_the_migration_files_and_invalid_markers_fail_closed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = _tok("{w}_model")
    # A marker exempts nothing outside the listed migration and persisted-format files.
    _write(repo, "tests/compat.py", f"# domain-owner-ok: removed field is ignored\nx = '{bad}'\n")
    assert gate.main(["tests/compat.py"], repo_root=repo) == 1
    _write(
        repo,
        "ui/web/src/live.test.ts",
        f"// domain-owner-ok: verifies removed {bad} field is ignored\nconst x = {{ {bad}: 1 }};\n",
    )
    assert gate.main(["ui/web/src/live.test.ts"], repo_root=repo) == 1
    _ = capsys.readouterr()

    rel = "services/agent_runner/agent_host/invocation/host_runtime/host_db/tests/test_migration.py"
    # Empty reason must fail closed.
    _write(repo, rel, f"x = '{bad}'  # domain-owner-ok:\n")
    assert gate.main([rel], repo_root=repo) == 1

    # Marker inside a string literal must fail closed.
    _write(repo, rel, f'x = "{bad} # domain-owner-ok: fake marker in string"\n')
    assert gate.main([rel], repo_root=repo) == 1
    assert f"{rel}:1:" in capsys.readouterr().out


def test_default_scan_uses_git_index_and_line_order(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _tok("{w}_local")
    second = _tok("{w}_runtime")
    _write(repo, "docs/z.md", f"clean\n  x = '{first}'  \n{second}\n")
    _write(repo, "docs/a.md", f"y = '{second}'\n")
    _write(repo, "untracked.txt", f"{first}\n")
    _ = subprocess.run(["git", "add", "docs/z.md", "docs/a.md"], cwd=repo, check=True)
    assert gate.main([], repo_root=repo) == 1
    assert capsys.readouterr().out == (
        f"docs/a.md:1: {second} | y = '{second}'\n"
        f"docs/z.md:2: {first} | x = '{first}'\n"
        f"docs/z.md:3: {second} | {second}\n"
    )
    _write(repo, "docs/a.md", "clean\n")
    _write(repo, "docs/z.md", "clean\n")
    assert gate.main([], repo_root=repo) == 0
    assert capsys.readouterr() == ("", "")


def test_missing_target_fails_before_scanning_existing_targets(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "bad.txt", _tok("{w}_runtime\n"))
    for args in (["typo.txt"], [str(repo / "typo.txt")], ["bad.txt", "typo.txt"]):
        assert gate.main(args, repo_root=repo) == 1
        output = capsys.readouterr()
        assert output.out == ""
        assert "target path(s) not found" in output.err
        assert "typo.txt" in output.err


def test_only_scope_and_tooling_widening(repo: Path) -> None:
    _write(repo, "docs/bad.md", _tok("{w}_runtime\n"))
    _write(repo, "docs/clean.md", "clean\n")
    _write(repo, "scripts/content_lint/tool.py", "")
    _write(
        repo,
        "meizel.policy.toml",
        '[lint]\ntooling = ["scripts/content_lint/", "scripts/lint/", "scripts/rules/", "scripts/structure/"]\n',
    )
    _ = subprocess.run(
        ["git", "add", "docs", "scripts", "meizel.policy.toml"], cwd=repo, check=True
    )
    assert gate.main(["--only", "docs/bad.md"], repo_root=repo) == 1
    assert gate.main(["--only", "docs/clean.md"], repo_root=repo) == 0
    assert gate.main(["--only"], repo_root=repo) == 0
    assert (
        gate.main(["--only", "docs/clean.md", "scripts/content_lint/tool.py"], repo_root=repo) == 1
    )


def test_unknown_only_target_is_rejected_before_explicit_scan(repo: Path) -> None:
    _write(repo, "docs/clean.md", "clean\n")
    with pytest.raises(SystemExit, match=r"not found: typo\.txt"):
        _ = gate.main(["docs/clean.md", "--only", "typo.txt"], repo_root=repo)


def _as_dict(value: object) -> dict[str, object]:
    assert is_object_dict(value)
    return value


def _as_list(value: object) -> list[object]:
    assert is_object_list(value)
    return value


def _load_yaml_dict(path: Path) -> dict[str, object]:
    return _as_dict(object_of(yaml.load, path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader))


def test_pre_commit_and_workflows_wire_domain_owner_gate() -> None:
    root = Path(__file__).resolve().parents[3]
    pre_commit = _load_yaml_dict(root / ".pre-commit-config.yaml")
    local_hooks: list[dict[str, object]] = []
    for entry in _as_list(pre_commit["repos"]):
        mapping = _as_dict(entry)
        if mapping.get("repo") == "local":
            local_hooks.extend(_as_dict(h) for h in _as_list(mapping["hooks"]))
    hook = next(h for h in local_hooks if h.get("id") == "lint-no-domain-owner")
    assert hook["entry"] == ".venv/bin/python scripts/content_lint/lint_no_domain_owner.py --only"
    assert hook["stages"] == ["pre-push", "manual"]

    ci = _load_yaml_dict(root / ".github/workflows/ci.yml")
    jobs = _as_dict(ci["jobs"])
    repo_lang = _as_dict(jobs["repo-language"])
    repo_lang_runs = [
        run
        for step in _as_list(repo_lang["steps"])
        if isinstance(run := _as_dict(step).get("run"), str)
    ]
    assert any("scripts/content_lint/lint_no_domain_owner.py" in run for run in repo_lang_runs)
