import json
import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from base.host.proc import run_bounded
from meiva_builtins.features.memory.template import validate
from tests.components.meiva.builtins.memory.tests.scaffolding.child_budget_snapshot import probe_uid

_CAP_CHILD = Path(__file__).with_name("child_note_cap.py")
_BUDGET_CHILD = Path(__file__).with_name("child_budget_snapshot.py")


def _validator() -> ModuleType:
    return validate


def w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def fm(**kw: str) -> str:
    lines = ["---"]
    for k, v in kw.items():
        lines.append(f"{k}: {v}")
    lines.append("---\nbody\n")
    return "\n".join(lines)


def build(root: Path) -> None:
    w(
        root,
        "MEMORY.md",
        "- [Good](good.md) — x\n- [Wrong title](titled.md)\n- [dup](dup.md)\n- [dup2](dup.md)\n- [gone](gone.md)\n- [http](https://x.md)\n- [Dirpointed](pointed/index.md)\n",
    )
    w(root, "good.md", fm(description="d"))
    w(
        root,
        "titled.md",
        fm(description="d"),
    )
    w(root, "dup.md", fm(description="d"))
    w(
        root,
        "orphan.md",
        fm(description="d"),
    )
    w(root, "nofm.md", "no frontmatter\n")
    w(root, "unclosed.md", "---\ntype: a\n")
    w(root, "badyaml.md", "---\n: : :\n  - [\n---\nx\n")
    w(root, "notmap.md", "---\n- a\n- b\n---\nx\n")
    w(root, "notype.md", "---\ndescription: d\n---\nx\n")
    w(
        root,
        "nulls.md",
        '---\ndescription: ""\n---\nx\n',
    )
    w(
        root,
        "ts.md",
        fm(description="d"),
    )
    w(
        root,
        "ts2.md",
        fm(description="d"),
    )
    w(
        root,
        "gen.md",
        fm(description="d"),
    )
    w(
        root,
        "gen2.md",
        "---\ndescription: d\n---\n",
    )
    w(
        root,
        "misread.md",
        "---\ndescription: has # hash\n---\n",
    )
    w(root, "badtype.md", fm(description="d"))
    w(
        root,
        "projects/alpha/a.md",
        fm(description="d"),
    )
    w(
        root,
        "misplaced.md",
        fm(description="d"),
    )
    w(
        root,
        "both.md",
        fm(description="d"),
    )
    w(
        root,
        "projects/beta/b.md",
        fm(description="d"),
    )
    w(
        root,
        "pointed/index.md",
        "- [Real Title](a.md)\n- [Wrong](b.md)\n- [dup](a.md)\n- [missing](zzz.md)\n- [d](sub/index.md)\n",
    )
    w(
        root,
        "pointed/a.md",
        fm(description="d"),
    )
    w(root, "pointed/b.md", fm(description="d"))
    w(root, "pointed/c.md", fm(description="d"))
    w(root, "noindex/n.md", fm(description="d"))
    w(root, "fmindex/index.md", "---\ndescription: d\n---\n- [n](n.md)\n")
    w(root, "fmindex/n.md", fm(description="d"))
    w(root, ".hidden/h.md", fm(description="d"))
    w(
        root,
        "fc.md",
        "<!-- fact-check: test -d /nonexistent_x -->\n<!-- fact-check: ! test -d / -->\n<!-- fact-check: rm -rf x -->\n<!-- fact-check: test -d / -->\n",
    )
    for i in range(22):
        w(root, f"many/n{i}.md", fm(description="d"))
    for i in range(21):
        w(root, f"dirs/d{i}/n.md", fm(description="d"))
        (root / f"many/empty{i}").mkdir()
    w(root, "unicode.md", "x")
    (root / "bad_utf.md").write_bytes(b"\xff\xfe")


_EXPECTED = {
    "validate_factchecks": [
        "fc.md: fact-check FAILED: !test -d /",
        "fc.md: fact-check FAILED: test -d /nonexistent_x",
        "fc.md: fact-check command not whitelisted: 'rm -rf x' (allowed: ['git', 'ls', 'test'])",
    ],
    "validate_file": {
        "MEMORY.md": ["Line 5: missing_path: gone.md", "Line 6: malformed_source: https://x.md"],
        "pointed/index.md": ["Line 4: missing_path: zzz.md", "Line 5: missing_path: sub/index.md"],
        "bad_utf.md": ["File is not valid UTF-8"],
        "badyaml.md": [
            "Invalid YAML: while parsing a block mapping\n"
            "expected <block end>, but found ':'\n"
            '  in "<unicode string>", line 1, column 1:\n'
            "    : : :\n"
            "    ^"
        ],
        "misread.md": [
            "Field 'description' is YAML-misread: raw text differs from the "
            "parsed value (an unquoted ' #' or ': ' truncates it) — wrap the "
            "value in double quotes"
        ],
        "notmap.md": ["Frontmatter must be a YAML mapping"],
        "unclosed.md": ["Unclosed YAML frontmatter"],
    },
    "validate_pointers": [
        "MEMORY.md: duplicate pointer dup.md (2x)",
        "MEMORY.md: pointer target invalid: gone.md",
        "MEMORY.md: pointer target invalid: https://x.md",
        "directory without pointer: .hidden/",
        "directory without pointer: dirs/",
        "directory without pointer: fmindex/",
        "directory without pointer: many/",
        "directory without pointer: noindex/",
        "directory without pointer: projects/",
        "orphan note (no pointer in MEMORY.md): bad_utf.md",
        "orphan note (no pointer in MEMORY.md): badtype.md",
        "orphan note (no pointer in MEMORY.md): badyaml.md",
        "orphan note (no pointer in MEMORY.md): both.md",
        "orphan note (no pointer in MEMORY.md): fc.md",
        "orphan note (no pointer in MEMORY.md): gen.md",
        "orphan note (no pointer in MEMORY.md): gen2.md",
        "orphan note (no pointer in MEMORY.md): misplaced.md",
        "orphan note (no pointer in MEMORY.md): misread.md",
        "orphan note (no pointer in MEMORY.md): nofm.md",
        "orphan note (no pointer in MEMORY.md): notmap.md",
        "orphan note (no pointer in MEMORY.md): notype.md",
        "orphan note (no pointer in MEMORY.md): nulls.md",
        "orphan note (no pointer in MEMORY.md): orphan.md",
        "orphan note (no pointer in MEMORY.md): ts.md",
        "orphan note (no pointer in MEMORY.md): ts2.md",
        "orphan note (no pointer in MEMORY.md): unclosed.md",
        "orphan note (no pointer in MEMORY.md): unicode.md",
    ],
    "validate_structure": [
        "(root): 22 md files, over the 20 cap — split into topical subdirectories",
        "dirs: 21 subdirectories, over the 20 cap — merge or re-group",
        "many: 22 md files, over the 20 cap — split into topical subdirectories",
    ],
}


@pytest.fixture(scope="module")
def bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("pool")
    build(root)
    return root


@pytest.mark.parametrize(
    "name",
    [
        "validate_structure",
        "validate_factchecks",
        "validate_pointers",
    ],
)
def test_bundle_validator_reports_its_violations(bundle: Path, name: str) -> None:
    validator = _validator()
    check: Callable[[Path], list[str]] = {
        "validate_structure": validator.validate_structure,
        "validate_factchecks": validator.validate_factchecks,
        "validate_pointers": validator.validate_pointers,
    }[name]
    assert sorted(check(bundle)) == _EXPECTED[name]


def test_retired_validators_are_removed() -> None:
    validator = _validator()
    assert not hasattr(validator, "validate_type_tag")
    assert not hasattr(validator, "validate_project_home")


def test_file_validator_reports_each_frontmatter_violation(bundle: Path) -> None:
    validate_file = _validator().validate_file
    found: dict[str, list[str]] = {}
    for note in sorted(bundle.rglob("*.md")):
        errors = validate_file(note)
        if errors:
            found[str(note.relative_to(bundle))] = sorted(errors)
    assert found == _EXPECTED["validate_file"]


def _note(tmp_path: Path, text: str, name: str = "n.md") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


_GOOD = "---\ndescription: What it holds\n---\n# A rule\n\nBody.\n"


def test_validate_note_accepts_a_complete_note(tmp_path: Path) -> None:
    validator = _validator()
    assert validator.validate_note(_note(tmp_path, _GOOD)) == []
    assert (
        validator.validate_note(
            _note(tmp_path, "# Pure Markdown\n\nHigh-level description.\n\nBody.\n", "pure.md")
        )
        == []
    )
    assert (
        validator.validate_note(
            _note(
                tmp_path, "---\ndescription: Optional frontmatter only\n---\n# Heading\n", "opt.md"
            )
        )
        == []
    )
    assert (
        validator.validate_note(
            _note(
                tmp_path,
                '---\ndescription: "Rule summary"\n'
                'verified: "2026-11-09"\nstale_after: "2026-12-01"\n---\n# Rule\n',
                "dream.md",
            )
        )
        == []
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("---\ntype: a\n", ["Unclosed YAML frontmatter"]),
        ("---\n- a\n- b\n---\nx\n", ["Frontmatter must be a YAML mapping"]),
        (
            "---\ndescription: has # hash\n---\n",
            [
                "Field 'description' is YAML-misread: raw text differs from the parsed value "
                "(an unquoted ' #' or ': ' truncates it) — wrap the value in double quotes"
            ],
        ),
        (
            "---\nsources: not-a-list\n---\n# Heading\n",
            [
                "Frontmatter key 'sources' is forbidden; allowed keys: description, verified, stale_after"
            ],
        ),
        (
            '---\nsources:\n  - "repo:meiva:a.py"\n  - "  "\n---\n# Heading\n',
            [
                "Frontmatter key 'sources' is forbidden; allowed keys: description, verified, stale_after"
            ],
        ),
        (
            "---\nverified: 2026-11-09\n---\n# Heading\n",
            [
                "Field 'verified' must be a quoted YYYY-MM-DD date string: datetime.date(2026, 11, 9)"
            ],
        ),
        (
            '---\nstale_after: "not-a-date"\n---\n# Heading\n',
            ["Field 'stale_after' must be a quoted YYYY-MM-DD date string: 'not-a-date'"],
        ),
        (
            "---\nverified: 2026-11-09 # trailing comment\n---\n# Heading\n",
            [
                "Field 'verified' must be a quoted YYYY-MM-DD date string: datetime.date(2026, 11, 9)",
            ],
        ),
        (
            "---\nstale_after: soon # comment\n---\n# Heading\n",
            [
                "Field 'stale_after' is YAML-misread: raw text differs from the parsed value "
                "(an unquoted ' #' or ': ' truncates it) — wrap the value in double quotes",
                "Field 'stale_after' must be a quoted YYYY-MM-DD date string: 'soon'",
            ],
        ),
    ],
)
def test_validate_note_reports_each_single_note_rule(
    tmp_path: Path, text: str, expected: list[str]
) -> None:
    assert sorted(_validator().validate_note(_note(tmp_path, text))) == sorted(expected)


def test_validate_note_applies_the_character_cap(tmp_path: Path) -> None:
    validator = _validator()
    cap = validator.note_char_cap()
    assert cap == 8000
    note = _note(tmp_path, _GOOD + "x" * (cap - len(_GOOD) + 1))
    assert validator.validate_note(note) == [f"Note is {cap + 1} characters, over the {cap} cap"]
    exact = _note(tmp_path, _GOOD + "x" * (cap - len(_GOOD)), "exact.md")
    assert validator.validate_note(exact) == []


def test_validate_note_cap_follows_the_hook_variable(tmp_path: Path) -> None:
    note = _note(tmp_path, _GOOD)

    run = run_bounded(
        [sys.executable, "-I", str(_CAP_CHILD), str(note)],
        env={"PATH": os.defpath, "MEIVA_MEMORY_NOTE_CAP": "50"},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [50, [f"Note is {len(_GOOD)} characters, over the 50 cap"]]


def test_validate_note_leaves_reserved_and_unreadable_files_to_validate_file(
    tmp_path: Path,
) -> None:
    validator = _validator()
    assert validator.validate_note(_note(tmp_path, "no frontmatter", "MEMORY.md")) == []
    assert validator.validate_note(tmp_path / "gone.md") == [
        f"File not found: {tmp_path / 'gone.md'}"
    ]
    binary = tmp_path / "bin.md"
    binary.write_bytes(b"\xff\xfe")
    assert validator.validate_note(binary) == ["File is not valid UTF-8"]


def test_note_helpers(tmp_path: Path) -> None:
    validator = _validator()
    assert validator.is_note_name("topic.md")
    assert validator.is_note_name("log.md")
    assert validator.is_note_name("INHERIT.md")
    assert not any(
        validator.is_note_name(name) for name in ("MEMORY.md", "index.md", "AGENTS.md", "x.txt")
    )
    parts = validator.note_parts(_GOOD)
    assert parts is not None
    frontmatter, body = parts
    assert frontmatter["description"] == "What it holds" and body == "# A rule\n\nBody.\n"
    assert validator.note_parts("no frontmatter") == ({}, "no frontmatter")
    assert validator.note_parts("---\nunclosed\n") is None
    assert validator.note_parts("---\n: : :\n  - [\n---\nx\n") is None


def test_inline_sources_resolve_files_and_skip_code(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    note = vault / "memory" / "ops" / "note.md"
    note.parent.mkdir(parents=True)
    evidence = vault / "sources" / "ruling.jsonl"
    evidence.parent.mkdir()
    evidence.write_text("{}")
    sibling = note.with_name("sibling.md")
    sibling.write_text("# Evidence")
    text = (
        "# Rule\n[Evidence](/sources/ruling.jsonl#L1)\n"
        "[Sibling](./sibling.md)\n`[ignored](https://example.com)`\n"
        "```md\n[ignored](repo:bad)\n```\n"
    )
    note.write_text(text)
    assert validate.body_links(text) == [(2, "/sources/ruling.jsonl#L1"), (3, "./sibling.md")]
    assert validate.validate_file(note, vault=vault) == []
    assert validate.resolve_link(note, vault, "/sources/ruling.jsonl") == (evidence, vault)
    for target, reason in [
        ("/sources", "not_a_file"),
        ("/missing", "missing_path"),
        ("../../../escape", "malformed_source"),
        ("env:HOME", "malformed_source"),
    ]:
        with pytest.raises(ValueError, match=reason):
            validate.resolve_link(note, vault, target)
    repo = tmp_path / "code"
    repo.mkdir()
    code = repo / "mod.py"
    code.write_text("x=1")
    assert validate.resolve_link(note, vault, "/repos/meiva/mod.py", {"meiva": repo}) == (
        code,
        repo,
    )
    with pytest.raises(ValueError, match="malformed_source"):
        validate.resolve_link(note, vault, "/repos/meiva/../outside", {"meiva": repo})


@pytest.mark.parametrize(
    ("text", "target"),
    [
        ("[the [old] rule](a.md)", "a.md"),
        ("[window [start, end)](a.md)", "a.md"),
        ("[\\[escaped\\]](a.md)", "a.md"),
        ("[x] then [a](a.md)", "a.md"),
    ],
)
def test_a_link_title_may_hold_brackets(text: str, target: str) -> None:
    assert validate.body_links(text) == [(1, target)]


def test_validator_scans_memory_tree_only(tmp_path: Path) -> None:
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "rule.md").write_text("# Rule")
    (tmp_path / "README.md").write_text("[External](https://example.com)")
    assert validate.validate_bundle(tmp_path) == ([], 1)


@pytest.mark.parametrize("value", ["null", "[]", "[a]"])
def test_sources_frontmatter_always_forbidden(tmp_path: Path, value: str) -> None:
    note = _note(tmp_path, f"---\nsources: {value}\n---\n# Rule")
    assert validate.validate_file(note) == [
        "Frontmatter key 'sources' is forbidden; allowed keys: description, verified, stale_after"
    ]


def test_markdown_link_parser_handles_nested_targets_and_tick_runs() -> None:
    text = (
        '[nested](/sources/a(b(c)).pdf "Title")\n'
        "``code ` [hidden](env:HOME) `` [visible](./note.md)\n"
        "~~~md\n[hidden](http://example.com)\n~~~\n[empty]()\n"
    )
    assert validate.body_links(text) == [(1, "/sources/a(b(c)).pdf"), (2, "./note.md"), (6, "")]


def test_repo_mapping_prefers_explicit_then_vault_then_home(tmp_path: Path) -> None:
    home = tmp_path / ".meiva"
    vault = home / "vault"
    mirror = vault / "repos" / "meiva"
    mirror.mkdir(parents=True)
    source = home / "source"
    source.mkdir()
    assert validate.source_repos(vault)["meiva"] == mirror
    assert validate.source_repos(vault, {"meiva": source})["meiva"] == source
    mirror.rmdir()
    assert validate.source_repos(vault)["meiva"] == source


def test_the_pool_maps_an_alias_to_a_checkout_with_a_link(tmp_path: Path) -> None:
    vault = tmp_path / ".meiva" / "vault"
    note = vault / "memory" / "note.md"
    note.parent.mkdir(parents=True)
    checkout = tmp_path / "example-repo"
    checkout.mkdir()
    (checkout / "mod.py").write_text("")
    note.write_text("[code](/repos/example/mod.py)\n")
    assert len(validate.validate_note(note, vault=vault)) == 1
    (vault / "repos").mkdir()
    (vault / "repos" / "example").symlink_to(checkout)
    assert validate.source_repos(vault) == {"example": checkout.resolve()}
    assert validate.validate_note(note, vault=vault) == []


@pytest.mark.parametrize(
    "target", ["/memory/x.md", "./x.md", "nested/../x.md", "/memory/x.md#claim"]
)
def test_pointer_resolution_normalizes_note_paths(tmp_path: Path, target: str) -> None:
    bundle = tmp_path / "memory"
    w(bundle, "x.md", "# Claim\n")
    (bundle / "nested").mkdir()
    w(bundle, "MEMORY.md", f"[Claim]({target})\n")
    assert validate.validate_pointers(bundle) == []


def test_pointer_duplicates_share_the_resolved_note_identity(tmp_path: Path) -> None:
    bundle = tmp_path / "memory"
    w(bundle, "x.md", "# Claim\n")
    w(bundle, "MEMORY.md", "[Relative](./x.md)\n[Absolute](/memory/x.md#claim)\n")
    assert validate.validate_pointers(bundle) == ["MEMORY.md: duplicate pointer x.md (2x)"]


@pytest.mark.parametrize("target", ["/memory/gone.md", "./gone.md", "/memory/directory.md"])
def test_pointer_invalid_targets_share_the_live_validator_message(
    tmp_path: Path, target: str
) -> None:
    bundle = tmp_path / "memory"
    w(bundle, "MEMORY.md", f"[Missing]({target})\n")
    (bundle / "directory.md").mkdir()
    assert validate.validate_pointers(bundle) == [f"MEMORY.md: pointer target invalid: {target}"]


def test_evidence_links_do_not_cover_notes(tmp_path: Path) -> None:
    bundle = tmp_path / "memory"
    w(tmp_path, "sources/x.md", "# Evidence\n")
    w(bundle, "x.md", "# Claim\n")
    w(bundle, "MEMORY.md", "[Evidence](/sources/x.md)\n")
    assert validate.validate_pointers(bundle) == ["orphan note (no pointer in MEMORY.md): x.md"]


@pytest.mark.parametrize(
    "key",
    [
        "type",
        "name",
        "title",
        "tags",
        "timestamp",
        "meiva_agent",
        "meiva_machine",
        "ava_agent",
        "ava_machine",
        "sources",
        "generated",
        "unknown",
        "42",
    ],
)
def test_unknown_frontmatter_keys_are_rejected(tmp_path: Path, key: str) -> None:
    errors = validate.validate_file(_note(tmp_path, f"---\n{key}: value\n---\n# Rule\n"))
    parsed_key = 42 if key == "42" else key
    assert errors == [
        f"Frontmatter key {parsed_key!r} is forbidden; allowed keys: description, verified, stale_after"
    ]


@pytest.mark.parametrize(
    "comment", ["<!-- agent-7 -->", "<!--ava-agent: 3-->", "<!--  ava-machine: box\n-->"]
)
def test_legacy_attribution_comments_are_rejected(tmp_path: Path, comment: str) -> None:
    assert validate.validate_file(_note(tmp_path, f"# Rule\n{comment}\n")) == [
        "Legacy HTML attribution comments are forbidden"
    ]


def test_other_html_comments_remain_valid(tmp_path: Path) -> None:
    assert validate.validate_file(_note(tmp_path, "# Rule\n<!-- fact-check: test -d / -->\n")) == []


# meiva:note
# The standalone producer keeps the pool's existing scope: MEMORY.md counts toward directory
# shape but is reserved from note length. The report reads actual limits, never adds a gate.
def test_budget_snapshot_uses_pool_limits_and_changed_paths(tmp_path: Path) -> None:
    w(tmp_path, "memory/MEMORY.md", "index")
    w(tmp_path, "memory/near.md", "x" * 7999)
    w(tmp_path, "memory/over.md", "x" * 8001)
    w(tmp_path, "memory/index.md", "ignored in directory count")
    (tmp_path / "memory/child").mkdir()
    snapshot = validate.budget_snapshot(tmp_path, ["./memory/near.md"])
    rows = snapshot["rows"]
    assert isinstance(rows, list)
    assert {row["kind"] for row in rows} == {
        "memory-note-characters",
        "memory-subdirectories",
        "memory-markdown-files",
    }
    by_key = {(row["kind"], row["location"]): row for row in rows}
    directory = by_key[("memory-markdown-files", str(tmp_path / "memory"))]
    assert (directory["current"], directory["limit"], directory["changed"]) == (3, 20, True)
    near = by_key[("memory-note-characters", str(tmp_path / "memory/near.md"))]
    assert (near["current"], near["limit"], near["changed"]) == (
        7999,
        validate.note_char_cap(),
        True,
    )
    assert not by_key[("memory-note-characters", str(tmp_path / "memory/over.md"))]["changed"]
    assert ("memory-note-characters", str(tmp_path / "memory/MEMORY.md")) not in by_key


def test_budget_snapshot_missing_pool_is_not_reported_as_zero(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="memory directory missing"):
        validate.budget_snapshot(tmp_path, [])


def test_report_cli_returns_measurements_without_executing_validation(tmp_path: Path) -> None:
    w(tmp_path, "memory/over.md", "x" * 8001)
    result = run_bounded(
        [
            sys.executable,
            "-I",
            validate.__file__,
            "--budget-report",
            "--bundle",
            str(tmp_path),
            "--changed",
            "memory/over.md",
        ],
        env={"PATH": os.defpath, "MEIVA_MEMORY_NOTE_CAP": "50"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    snapshot = json.loads(result.stdout)
    assert snapshot["schema"] == "meizel.budgets/v1"
    [note] = [row for row in snapshot["rows"] if row["kind"] == "memory-note-characters"]
    assert (note["current"], note["limit"], note["changed"]) == (8001, 50, True)


@pytest.mark.parametrize("name", ["/outside.md", "../outside.md"])
def test_budget_changed_paths_cannot_claim_another_vault(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="relative to the Vault"):
        validate.budget_snapshot(tmp_path, [name])


# meiva:note
# Root containers exercise the same real denial as ordinary users: only the isolated child
# selects a nonprivileged UID and creates its own temporary files. No skip hides a missing probe.
def test_budget_snapshot_fails_visibly_on_unreadable_subdirectory(tmp_path: Path) -> None:
    uid = probe_uid(tmp_path.stat().st_uid)
    result = run_bounded(
        [sys.executable, "-I", str(_BUDGET_CHILD), str(uid)],
        env={"PATH": os.defpath},
        close_fds=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "setup=denied snapshot=permission-error"


@pytest.mark.parametrize(("owner", "target"), [(0, 65534), (1000, 1000), (65534, 65534)])
def test_permission_probe_selects_nonprivileged_child_without_changing_parent(
    owner: int,
    target: int,
) -> None:
    assert probe_uid(owner) == target


def test_permission_probe_refuses_root_before_touching_snapshot() -> None:
    result = run_bounded(
        [sys.executable, "-I", str(_BUDGET_CHILD), "0"],
        env={"PATH": os.defpath},
        close_fds=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "setup: a positive unprivileged UID is required" in result.stderr


def test_template_snapshot_names_its_scope_and_binds_changed_identity(tmp_path: Path) -> None:
    w(tmp_path, "memory/note.md", "small")
    snapshot = validate.budget_snapshot(tmp_path, ["memory/note.md"])
    assert snapshot["owner"] == "memory-template"
    assert "memory-index-characters" not in snapshot["expected_kinds"]
    provenance = snapshot["provenance"]
    assert provenance["root"] == provenance["changed_root"] == str(tmp_path)
    assert provenance["snapshot"] == provenance["changed_snapshot"]
    assert "not live Vault index" in provenance["inventory"]


def _git(checkout: Path, *args: str) -> None:
    assert run_bounded(["git", "-C", str(checkout), *args], timeout=60).returncode == 0


def _pool(tmp_path: Path, files: dict[str, str]) -> Path:
    """A checkout whose `files`, relative to `memory/`, are staged."""
    for name, text in files.items():
        w(tmp_path / "memory", name, text)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    return tmp_path


_INDEXED = {
    "MEMORY.md": "- [ops/](ops/index.md) — notes\n",
    "ops/index.md": "* [a](a.md)\n* [b](b.md)\n",
    "ops/a.md": "a\n",
    "ops/b.md": "b\n",
}


def test_an_index_line_or_pointer_that_a_merge_left_twice_is_reported(tmp_path: Path) -> None:
    index = (
        "---\ndescription: d\n---\n# ops\n\n"
        "* [a [old]](a.md) - what it holds\n"
        "* [b](b.md) - see [a](a.md)\n"
        "* [a](a.md) - what it holds now\n"
        "* [b](b.md) - see [a](a.md)\n"
        "```\nsame\nsame\n```\n---\n## ops\n---\n## ops\n"
    )
    memory = "Shared by all.\n\nShared by all.\n" + _INDEXED["MEMORY.md"]
    pool = _pool(tmp_path, {**_INDEXED, "MEMORY.md": memory, "ops/index.md": index})
    assert validate.validate_bundle(pool)[0] == [
        "MEMORY.md: duplicate line (lines 1 and 3): Shared by all.",
        "ops/index.md: duplicate line (lines 7 and 9): * [b](b.md) - see [a](a.md)",
        "ops/index.md: duplicate pointer a.md (lines 6 and 8)",
        "ops/index.md: duplicate pointer b.md (lines 7 and 9)",
    ]


def test_an_unstaged_draft_does_not_refuse_the_pool(tmp_path: Path) -> None:
    pool = _pool(tmp_path, _INDEXED)
    draft = "[gone](gone.md)\n"
    w(pool / "memory", "draft.md", draft)
    for number in range(21):
        w(pool / "memory", f"ops/draft{number}/n.md", draft)
    assert validate.validate_bundle(pool) == ([], 4)

    found = ["draft.md: Line 1: missing_path: gone.md"]
    assert validate.validate_notes([pool / "memory" / "draft.md"], pool) == (found, 1)
    _git(pool, "add", "memory/draft.md")
    orphan = "orphan note (no pointer in MEMORY.md): draft.md"
    assert validate.validate_bundle(pool) == ([orphan, *found], 5)


def test_the_pool_check_applies_the_note_cap(tmp_path: Path) -> None:
    pool = _pool(tmp_path, {**_INDEXED, "ops/a.md": "\u5b57" * (validate.note_char_cap() + 1)})
    assert validate.validate_bundle(pool)[0] == [
        "ops/a.md: Note is 8001 characters, over the 8000 cap"
    ]


def test_links_into_code_checkouts_can_be_left_out(tmp_path: Path) -> None:
    text = "[code](/repos/nowhere/x.py)\n[gone](gone.md)\n"
    memory = _INDEXED["MEMORY.md"] + "- [docs](/repos/nowhere/README.md)\n"
    pool = _pool(tmp_path, {**_INDEXED, "MEMORY.md": memory, "ops/a.md": text})
    command = [sys.executable, validate.__file__, "--bundle", str(pool)]

    def run(*options: str) -> str:
        result = run_bounded([*command, *options], capture_output=True, text=True, timeout=60)
        assert result.returncode == 1
        return result.stderr

    note = ("--file", str(pool / "memory/ops/a.md"))
    for scope in ((), note):
        everything, local = run(*scope), run(*scope, "--skip-repo-links")
        assert "missing_path: /repos/nowhere/x.py" in everything
        assert "/repos/nowhere" not in local
        assert "missing_path: gone.md" in everything and "missing_path: gone.md" in local
    assert "not inside" in run("--file", str(tmp_path / "elsewhere.md"))


@pytest.mark.parametrize(("size", "accepted"), [(8000, True), (8001, False)])
def test_the_commit_hook_counts_the_staged_characters(
    tmp_path: Path, size: int, *, accepted: bool
) -> None:
    pool = _pool(tmp_path, {**_INDEXED, "ops/a.md": "\u5b57" * size})
    template = Path(validate.__file__).parent
    _ = shutil.copytree(template / ".githooks", pool / ".githooks")
    _ = shutil.copy(template / "validate.py", pool)
    w(pool / "memory", "ops/a.md", "edited after staging")
    path = os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"]))
    result = run_bounded(
        [str(pool / ".githooks" / "pre-commit")],
        cwd=pool,
        env={"PATH": path, "HOME": str(tmp_path), "LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (result.returncode == 0) is accepted, result.stderr
    assert ("ops/a.md is 8001 chars, over the 8000 cap" in result.stderr) is not accepted
