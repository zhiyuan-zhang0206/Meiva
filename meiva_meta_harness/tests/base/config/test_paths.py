"""base.paths — per-agent workspace layout."""

from pathlib import Path

from base import paths


def test_file_anchored_roots_resolve_to_the_checkout_root() -> None:
    """Modules that locate the checkout from their own `__file__` count their
    package depth: the paths door lands on this checkout."""
    checkout = Path(__file__).resolve().parents[4]
    assert (checkout / "base" / "__init__.py").is_file()
    assert paths.repo_root() == checkout
