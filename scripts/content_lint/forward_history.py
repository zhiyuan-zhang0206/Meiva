# meiva:link db/docs/migrations.md

import ast
from hashlib import sha256
from pathlib import Path

from base.deploy.schema.migration_history import RESET_ANCHOR, RESET_INVENTORY
from base.deploy.schema.migration_layout import git_probe, migration_stem

_MANIFEST = "base/deploy/schema/forward_markers.py"


def _identity(entry: ast.expr) -> tuple[str, str]:
    if not (
        isinstance(entry, ast.Call)
        and isinstance(entry.func, ast.Name)
        and entry.func.id == "ForwardMigration"
    ):
        raise ValueError("use a ForwardMigration constructor for each forward marker")
    keywords = {keyword.arg: keyword.value for keyword in entry.keywords}
    name = entry.args[0] if entry.args else keywords.get("name")
    digest = entry.args[2] if len(entry.args) >= 3 else keywords.get("sql_sha256")
    if not (
        isinstance(name, ast.Constant)
        and isinstance(name.value, str)
        and isinstance(digest, ast.Constant)
        and isinstance(digest.value, str)
    ):
        raise TypeError("use literal strings for forward marker names and SQL digests")
    return name.value, digest.value


def _manifest_identities(source: str) -> dict[str, str]:
    declarations = [
        node.value
        for node in ast.parse(source).body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "FORWARD_MIGRATIONS"
    ]
    if len(declarations) != 1 or not isinstance(declarations[0], ast.Tuple):
        raise ValueError("declare FORWARD_MIGRATIONS as one annotated tuple")
    identities: dict[str, str] = {}
    for entry in declarations[0].elts:
        name, digest = _identity(entry)
        if name in identities:
            raise ValueError(f"duplicate forward marker {name}")
        identities[name] = digest
    return identities


def _base_manifest(repo: Path, base: str | None) -> dict[str, str]:
    if base is None:
        return {}
    listing = git_probe(["ls-tree", "-z", base, "--", _MANIFEST], cwd=repo)
    if listing.returncode:
        raise ValueError(f"cannot locate forward manifest at {base}: {listing.stderr.strip()}")
    if not listing.stdout:
        return {}
    source = git_probe(["show", f"{base}:{_MANIFEST}"], cwd=repo)
    if source.returncode:
        raise ValueError(f"cannot read forward manifest at {base}: {source.stderr.strip()}")
    return _manifest_identities(source.stdout)


def _check_sql_files(migrations: Path, head: dict[str, str]) -> list[str]:
    if not head:
        return []
    errors: list[str] = []
    found: set[str] = set()
    forward_digests = set(head.values())
    for path in migrations.rglob("*.sql"):
        name = migration_stem(path.name)
        if name is None or not path.is_file():
            continue
        digest = sha256(path.read_bytes()).hexdigest()
        identity = head.get(name)
        if identity is not None:
            found.add(name)
            if digest != identity:
                errors.append(f"{name}: SQL digest differs from the forward manifest")
        elif digest in forward_digests:
            errors.append(f"{name}: registered forward SQL cannot run as an ordinary migration")
    errors.extend(
        f"{name}: registered forward SQL is missing" for name in sorted(head.keys() - found)
    )
    return errors


def check_forward_history(
    repo: Path,
    migrations: Path,
    base: str | None,
    *,
    reset_names: frozenset[str] = RESET_INVENTORY | {RESET_ANCHOR},
) -> list[str]:
    try:
        old = _base_manifest(repo, base)
        manifest_file = repo / _MANIFEST
        head = (
            _manifest_identities(manifest_file.read_text("utf-8"))
            if manifest_file.is_file()
            else {}
        )
        errors = _check_sql_files(migrations, head)
    except (OSError, SyntaxError, TypeError, ValueError) as exc:
        return [f"cannot verify forward marker history: {exc}"]
    for name, digest in old.items():
        if name not in head:
            errors.append(f"{name}: registered forward marker was removed or renamed")
        elif head[name] != digest:
            errors.append(f"{name}: registered forward SQL digest changed")
    errors.extend(
        f"{name}: registered forward marker cannot enter frozen reset history"
        for name in sorted((old.keys() | head.keys()) & reset_names)
    )
    return errors
