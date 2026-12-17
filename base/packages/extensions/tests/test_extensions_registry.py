"""The extension archive: deterministic packing and safe unpacking
(`base/packages/extensions/registry.py`).

Packing the same tree twice must give byte-identical archives, and unpacking must refuse an
entry that escapes its destination.
"""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from base.packages.extensions import registry as reg


def _tree(root: Path, files: dict[str, str]) -> Path:
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return root


class TestContentAddressing:
    def test_packing_is_deterministic(self, tmp_path: Path) -> None:
        """Byte-identical for identical content — the property the whole
        content-addressing scheme rests on. A tar embedding mtimes would store
        different bytes under the same hash on two machines."""
        a = _tree(tmp_path / "a", {"SKILL.md": "hello", "ref/x.md": "world"})
        b = _tree(tmp_path / "b", {"SKILL.md": "hello", "ref/x.md": "world"})
        assert reg.pack_tree(a) == reg.pack_tree(b)

    def test_different_content_packs_differently(self, tmp_path: Path) -> None:
        a = _tree(tmp_path / "a", {"SKILL.md": "hello"})
        b = _tree(tmp_path / "b", {"SKILL.md": "goodbye"})
        assert reg.pack_tree(a) != reg.pack_tree(b)

    def test_ignored_names_are_excluded(self, tmp_path: Path) -> None:
        """`__pycache__` / `.git` must not change the hash, or every machine
        that ever imported the package computes a different identity."""
        clean = _tree(tmp_path / "clean", {"SKILL.md": "hello"})
        dirty = _tree(
            tmp_path / "dirty",
            {"SKILL.md": "hello", "__pycache__/x.pyc": "junk", ".git/config": "junk"},
        )
        assert reg.pack_tree(clean) == reg.pack_tree(dirty)

    def test_round_trip_restores_the_tree(self, tmp_path: Path) -> None:
        src = _tree(tmp_path / "src", {"SKILL.md": "hello", "ref/deep/x.md": "world"})
        reg.unpack_tree(reg.pack_tree(src), tmp_path / "dest")
        assert (tmp_path / "dest" / "SKILL.md").read_text() == "hello"
        assert (tmp_path / "dest" / "ref/deep/x.md").read_text() == "world"

    def test_an_escaping_entry_is_refused(self, tmp_path: Path) -> None:
        """Blob content arrives from outside the cluster. A `../` entry would
        write outside the extension's own directory."""

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            info = tarfile.TarInfo(name="../escaped.md")
            info.size = 4
            tar.addfile(info, io.BytesIO(b"evil"))
        with pytest.raises(ValueError, match="escapes the destination"):
            reg.unpack_tree(buf.getvalue(), tmp_path / "dest")
        assert not (tmp_path / "escaped.md").exists()
