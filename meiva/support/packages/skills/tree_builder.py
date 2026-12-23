from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from base.packages.skills.names import SkillIdentity, SkillIdentityMismatch, match_key
from base.packages.skills.tree import (
    NS,
    Leaf,
    Skill,
    SkillNameCollision,
    Tree,
    claim,
    descend,
)
from meiva.support.packages.skills.index_plan import SkillFile

__all__ = ["SkillIndexBuilder"]

_log = logging.getLogger("meiva.support.packages.skills.tree_builder")


def _is_staging_residue(rel: tuple[str, ...]) -> bool:
    """A dot-prefixed (hidden) top-level folder is never a skill: staging residue of a writer
    (`.<name>.new`) or a tool's own directory (`.git`)."""
    return bool(rel) and rel[0].startswith(".")


# meiva:note
# Builds the skill namespace tree from the entries of each mount root (the `SkillIndex` entries the
# caller scanned). Mounts within one layer share `_claimed`: of two folders that claim one name
# the first is mounted and the other is skipped with a warning; `new_layer` starts a layer whose
# mounts override the earlier ones (a provider root). A SKILL.md whose content is already mounted is left out (`_seen_hashes`).
# meiva:link meiva/skills/README.md
class SkillIndexBuilder:
    def __init__(self, base_ns: tuple[str, ...] = ()) -> None:
        self.tree: Tree = {}
        self._base_ns = base_ns
        self._claimed: dict[tuple[str, ...], str] = {}
        self._seen_hashes: set[str] = set()
        self._root = Path()
        self._prefix: tuple[str, ...] = ()

    def new_layer(self) -> None:
        self._claimed = {}

    def mount(self, root: Path, entries: Sequence[SkillFile]) -> None:
        """Mount every folder under `root` at its path below `root`."""
        self._mount(root, (), entries)

    def mount_skill(self, folder: Path, entries: Sequence[SkillFile]) -> None:
        """Mount `folder` itself as one skill at the tree root, named by its own SKILL.md: a
        built-in skill whose source folder name need not be its skill name. A folder without a
        usable SKILL.md of its own is skipped with a warning, like any malformed skill."""
        own = next((e for e in entries if not e.rel), None)
        if own is None or own.name is None:
            _log.warning("skipping built-in skill folder %s: no usable SKILL.md", folder)
            return
        self._mount(folder, (own.name,), entries)

    def _mount(self, root: Path, prefix: tuple[str, ...], entries: Sequence[SkillFile]) -> None:
        self._root, self._prefix = root, prefix
        for entry in entries:
            self._mount_folder_skill(entry)
            self._mount_folder_index(entry)

    def _folder(self, rel: tuple[str, ...]) -> Path:
        """The folder a mounted path `rel` (prefix included) came from."""
        return self._root.joinpath(*rel[len(self._prefix) :])

    def _mount_folder_skill(self, entry: SkillFile) -> None:
        skill_md = entry.skill_md
        if skill_md is None:
            return
        if _is_staging_residue(entry.rel):
            return
        rel = self._prefix + entry.rel
        if entry.content_hash in self._seen_hashes:
            return
        if entry.error is not None:
            _log.warning("skipping malformed skill %s: %s", skill_md, entry.error)
            return
        if entry.security_rules:
            _log.warning(
                "refusing to mount skill %s: supply-chain scan flagged %s",
                skill_md,
                ", ".join(entry.security_rules),
            )
            return
        name = entry.name
        description = entry.description
        if name is None or description is None:
            raise RuntimeError(f"skill index contract violated for {skill_md}")
        skill: Skill = {
            "name": name,
            "description": description,
            "path": str(entry.folder),
            "namespace": (),
        }
        key = match_key(name)
        try:
            if rel:
                SkillIdentity.from_dir(rel[-1]).verify(SkillIdentity.from_frontmatter(name))
            self._claim_paths(rel, key, str(skill_md.parent))
        except (SkillIdentityMismatch, SkillNameCollision) as exc:
            _log.warning("skipping skill %s: %s", skill_md, exc)
            return
        if entry.content_hash is not None:
            self._seen_hashes.add(entry.content_hash)
        ns = self._base_ns + rel[:-1] if rel else self._base_ns
        skill["namespace"] = ns
        parent = descend(self.tree, ns)
        self._stamp_folders(rel, include_self=False)
        existing = parent.get(key)
        if isinstance(existing, NS):
            existing.skill = skill
        else:
            parent[key] = Leaf(skill)
            self._maybe_promote(parent, key, skill, ns)

    def _mount_folder_index(self, entry: SkillFile) -> None:
        index_md = entry.index_md
        if index_md is None:
            return
        rel = self._prefix + entry.rel
        if not rel or _is_staging_residue(entry.rel):
            return
        if entry.index_text is None:
            return
        descend(self.tree, self._base_ns + rel).doc = entry.index_text
        self._stamp_folders(rel, include_self=True)

    # meiva:note
    # Record on each namespace node along `rel` the folder it came from (first mount wins).
    def _stamp_folders(self, rel: tuple[str, ...], *, include_self: bool) -> None:
        node: Tree | NS = self.tree
        for seg in self._base_ns:
            base = node[match_key(seg)]
            if not isinstance(base, NS):
                return
            node = base
        stop = len(rel) if include_self else len(rel) - 1
        for depth in range(stop):
            child = node[match_key(rel[depth])]
            if not isinstance(child, NS):
                return
            if child.path is None:
                child.path = str(self._folder(rel[: depth + 1]))
            node = child

    def _claim_paths(self, rel: tuple[str, ...], key: str, src: str) -> None:
        attr_path = tuple(match_key(seg) for seg in self._base_ns)
        for depth in range(len(rel) - 1):
            attr_path += (match_key(rel[depth]),)
            claim(self._claimed, attr_path, str(self._folder(rel[: depth + 1])))
        claim(self._claimed, (*attr_path, key), src)

    def _maybe_promote(self, parent: NS, key: str, skill: Skill, ns: tuple[str, ...]) -> None:
        if ns and parent.skill is None and key == match_key(ns[-1]):
            parent.skill = {
                "name": skill["name"],
                "description": skill["description"],
                "path": skill["path"],
                "namespace": ns[:-1],
            }
