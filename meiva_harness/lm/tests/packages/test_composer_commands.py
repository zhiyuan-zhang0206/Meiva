from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.packages import composer_commands
from base.packages.composer_commands import CommandCatalog, CommandSources
from base.packages.skills.tree import Skill
from base.paths import meiva_home
from meiva_harness.lm.tests.packages.composer_inputs import CommandInputs


def _on(_domain: str, _field: str) -> object:
    return True


@pytest.fixture
def command_inputs(tmp_path: Path) -> CommandInputs:
    return CommandInputs(
        CommandSources(
            builtin_commands=tmp_path,
            user_commands=tmp_path / "user-commands",
        )
    )


def _write(d: Path, name: str, text: str) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text, encoding="utf-8")


def test_scan_dir_parses_frontmatter(tmp_path: Path):
    _write(
        tmp_path,
        "recap.md",
        "---\ndescription: recap it\ninstruction-hint: a focus\n---\n\nDo the recap.\n",
    )
    assert composer_commands.scan_dir(tmp_path, ())["recap"] == {
        "name": "recap",
        "description": "recap it",
        "instruction_hint": "a focus",
        "body": "Do the recap.",
        "skill_target": None,
    }


def test_scan_dir_skips_a_file_it_cannot_read(tmp_path: Path, loguru_records: LogRecords):
    (tmp_path / "bad.md").write_bytes(b"\xff\xfe")
    (tmp_path / "gone.md").symlink_to(tmp_path / "nowhere")
    _write(tmp_path, "good.md", "fine")
    assert set(composer_commands.scan_dir(tmp_path, ())) == {"good"}
    bad, gone = loguru_records.messages("WARNING")
    assert "bad.md" in bad and "gone.md" in gone


def test_discover_dedups_later_source_wins(tmp_path: Path, command_inputs: CommandInputs):
    early, late = tmp_path / "early", tmp_path / "late"
    _write(early, "dup.md", "early body")
    _write(late, "dup.md", "late body")
    command_inputs.locations = replace(
        command_inputs.locations, builtin_commands=early, user_commands=late
    )
    out = {
        c["name"]: c for c in composer_commands.discover_commands([], environment=command_inputs)
    }
    assert out["dup"]["body"] == "late body"


def test_expand_passes_through_non_command():
    assert composer_commands.expand_command("just chatting", []) == "just chatting"
    assert composer_commands.expand_command("/", []) == "/"


def test_expand_passes_through_unknown_command():
    assert composer_commands.expand_command("/nope do x", []) == "/nope do x"


def _file_command(name: str, body: str) -> composer_commands.Command:
    return {
        "name": name,
        "description": "",
        "instruction_hint": "",
        "body": body,
        "skill_target": None,
    }


def test_expand_known_command_with_arg():
    commands = [_file_command("recap", "Recap it.")]
    assert composer_commands.expand_command("/recap just the PRs", commands) == (
        "Command /recap:\nRecap it.\nAdditional message: just the PRs"
    )


def _fake_skill(name: str, namespace: tuple[str, ...] = ()) -> Skill:
    return {
        "name": name,
        "description": f"{name} skill",
        "path": "/x",
        "shown_path": "/x",
        "namespace": namespace,
    }


def _skill_catalog(*skills: Skill) -> list[composer_commands.Command]:
    return list(composer_commands.skill_commands(skills).values())


def test_skill_as_command_namespaced():
    commands = _skill_catalog(_fake_skill("brainstorming", ("demo",)))
    out = {c["name"]: c for c in commands}
    assert "demo:brainstorming" in out
    assert out["demo:brainstorming"]["skill_target"] == "demo.brainstorming"
    expanded = composer_commands.expand_command("/demo:brainstorming a login form", commands)
    assert "meiva.help(meiva.skills.demo.brainstorming)" in expanded
    assert expanded.endswith("Additional message: a login form")


def test_explicit_command_overrides_skill_as_command(tmp_path: Path, command_inputs: CommandInputs):
    _write(tmp_path, "foo.md", "explicit prompt body")
    out = {
        c["name"]: c
        for c in composer_commands.discover_commands(
            [_fake_skill("foo")], environment=command_inputs
        )
    }
    assert out["foo"]["skill_target"] is None
    assert out["foo"]["body"] == "explicit prompt body"


@pytest.mark.parametrize("operation", ["discover", "expand"])
def test_expand_passthrough_when_disabled(
    tmp_path: Path, command_inputs: CommandInputs, operation: str
):
    _write(tmp_path, "recap.md", "Recap it.")
    reads: list[None] = []
    refuse_reads = False

    def skills() -> Sequence[Skill]:
        reads.append(None)
        if refuse_reads:
            raise OSError("Skill registry is unavailable")
        return []

    catalog = CommandCatalog(skills=skills, environment=command_inputs)
    assert catalog.expand("/recap just the PRs").startswith("Command /recap:")
    assert reads == [None]
    source_reads = command_inputs.source_reads
    command_inputs.enabled_value = False
    refuse_reads = True
    reads.clear()
    if operation == "discover":
        assert catalog.discover() == []
    else:
        assert catalog.expand("/recap just the PRs") == "/recap just the PRs"
    assert reads == []
    assert command_inputs.source_reads == source_reads


def test_catalog_plain_text_does_not_read_skills():
    def unavailable_skills() -> Sequence[Skill]:
        raise OSError("Skill registry is unavailable")

    catalog = CommandCatalog.system(skills=unavailable_skills, home=meiva_home(), read_field=_on)
    assert catalog.expand("check /recap output") == "check /recap output"


def test_catalog_reads_command_files_afresh(tmp_path: Path):
    commands_dir = tmp_path / "commands"
    _write(commands_dir, "recap.md", "First version.")
    skill: Skill = {
        "name": "local",
        "description": "Local skill",
        "path": str(tmp_path),
        "shown_path": str(tmp_path),
        "namespace": (),
    }
    catalog = CommandCatalog.system(skills=lambda: [skill], home=meiva_home(), read_field=_on)
    assert catalog.expand("/local:recap") == "Command /local:recap:\nFirst version."
    _write(commands_dir, "recap.md", "Second version.")
    assert catalog.expand("/local:recap") == "Command /local:recap:\nSecond version."


def test_chain_expands_every_command_in_the_order_typed():
    commands = [_file_command("recap", "Recap it."), _file_command("review", "Review it.")]
    out = composer_commands.expand_command("/recap /review", commands)
    assert out.index("Command /recap:\nRecap it.") < out.index("Command /review:\nReview it.")
    flipped = composer_commands.expand_command("/review /recap", commands)
    assert flipped.index("Command /review:") < flipped.index("Command /recap:")


def test_chain_gives_each_command_its_own_argument():
    commands = [_file_command("recap", "Recap it."), _file_command("review", "Review it.")]
    out = composer_commands.expand_command("/recap just the PRs /review the migration", commands)
    assert "Command /recap:\nRecap it.\nAdditional message: just the PRs" in out
    assert "Command /review:\nReview it.\nAdditional message: the migration" in out


def test_slash_token_that_is_not_a_command_stays_in_the_argument():
    commands = [_file_command("recap", "Recap it.")]
    assert composer_commands.expand_command("/recap check /path/to/file", commands) == (
        "Command /recap:\nRecap it.\nAdditional message: check /path/to/file"
    )


def test_expand_for_external_reads_skill_md_and_strips_frontmatter(
    tmp_path: Path, command_inputs: CommandInputs
):
    skill_dir = tmp_path / "skills" / "demo-skill"
    _write(
        skill_dir,
        "SKILL.md",
        "---\nname: demo-skill\ndescription: Demo skill\n---\n\n# Demo\n\nFollow these steps.\n",
    )
    _write(tmp_path, "recap.md", "---\ndescription: Recap\n---\nSummarize the thread.\n")
    _write(tmp_path, "compact.md", "---\ndescription: Compact\n---\nCompact now.\n")
    skill: Skill = {
        "name": "demo-skill",
        "description": "Demo skill",
        "path": str(skill_dir),
        "shown_path": "~/.meiva/skills/demo-skill",
        "namespace": (),
    }
    catalog = CommandCatalog(skills=lambda: [skill], environment=command_inputs)

    expanded_skill = catalog.expand_for_external("/demo-skill focus on tests")
    assert (
        "/demo-skill invokes the demo-skill skill (skill directory: ~/.meiva/skills/demo-skill):"
        in expanded_skill
    )
    assert "# Demo\n\nFollow these steps." in expanded_skill
    assert "description: Demo skill" not in expanded_skill
    assert "meiva.help(" not in expanded_skill
    assert "Additional message: focus on tests" in expanded_skill

    expanded_cmd = catalog.expand_for_external("/recap just the PRs")
    assert (
        expanded_cmd == "Command /recap:\nSummarize the thread.\nAdditional message: just the PRs"
    )

    assert catalog.expand_for_external("/compact") == "Command /compact:\nCompact now."
    assert (
        catalog.expand_for_external("/compact please")
        == "Command /compact:\nCompact now.\nAdditional message: please"
    )

    # Chaining file command + skill works
    chained = catalog.expand_for_external("/recap week /demo-skill check")
    assert "Command /recap:\nSummarize the thread.\nAdditional message: week" in chained
    assert "skill directory: ~/.meiva/skills/demo-skill" in chained
    assert "Additional message: check" in chained


def test_system_catalog_reads_the_enabled_flag_through_the_handed_reader(tmp_path: Path):
    asked: list[tuple[str, str]] = []

    def off(domain: str, field: str) -> object:
        asked.append((domain, field))
        return False

    catalog = CommandCatalog.system(skills=list, home=tmp_path, read_field=off)
    assert catalog.discover() == []
    assert catalog.expand("/recap") == "/recap"
    assert asked == [("agent", "commands_enabled"), ("agent", "commands_enabled")]
    on = CommandCatalog.system(skills=list, home=tmp_path, read_field=_on)
    assert {"recap", "compact"} <= {c["name"] for c in on.discover()}
