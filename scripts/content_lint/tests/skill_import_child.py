"""Run the skill linter in a new interpreter and inspect its loaded modules."""

import sys
from pathlib import Path


def main(home: Path) -> None:
    assert "meiva" not in sys.modules
    from scripts.content_lint.lint_skill_descriptions import main as lint_descriptions

    assert lint_descriptions(repo_root=home) == 0
    assert "meiva" not in sys.modules


if __name__ == "__main__":
    main(Path(sys.argv[1]))
