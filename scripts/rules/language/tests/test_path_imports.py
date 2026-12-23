from __future__ import annotations

import ast

import pytest

from scripts.rules.language import path_imports

_SKILL = "meiva_builtins/skills/demo/reference/run.py"
# meiva:note
# The two lists `meizel.policy.toml` states for this rule, so the test proves the rule rather
# than the policy file it happens to sit next to.
_SCOPES = path_imports.Scopes(scope=("meiva_builtins/",), skills=("meiva_builtins/skills/",))


def _sites(source: str, rel_path: str = _SKILL) -> dict[str, list[int]]:
    return path_imports.measure(ast.parse(source), rel_path, _SCOPES)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("import sys\nsys.path.insert(0, 'x')\n", "sys.path"),
        (
            "import importlib.util\nimportlib.util.spec_from_file_location('m', 'x.py')\n",
            "importlib.util.spec_from_file_location",
        ),
        ("import runpy\nrunpy.run_path('x.py')\n", "runpy.run_path"),
    ],
)
def test_each_path_import_form_is_a_site(source: str, target: str) -> None:
    assert _sites(source) == {f"{_SKILL}::{target}": [2]}


def test_reading_sys_path_is_not_a_site() -> None:
    assert _sites("import sys\nprint(sys.path)\n") == {}


def test_only_meiva_builtins_is_in_scope() -> None:
    source = "import sys\nsys.path.insert(0, 'x')\n"
    assert _sites(source, "meiva_meta_harness/cli/python_install.py") == {}
    assert _sites(source, "meiva/shell/sessions.py") == {}


def test_the_within_skill_file_guard_is_not_a_site() -> None:
    source = (
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
    )
    assert _sites(source, "meiva_builtins/skills/integrations/gmail/scripts/feed.py") == {}


def test_a_guard_outside_its_own_skill_is_still_a_site() -> None:
    source = (
        "import sys\nfrom pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent "
        "/ 'audio-transcribe' / 'scripts'))\n"
    )
    assert _sites(source, "meiva_builtins/skills/integrations/gmail/scripts/transcribe.py") != {}
