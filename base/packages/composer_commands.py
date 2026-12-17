from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Protocol, Self, TypedDict

from base.host.runtime_interpreter import external_plugin_read_root
from base.log import logger
from base.packages.docs.frontmatter import FrontmatterError, parse_frontmatter
from base.packages.plugins.flags import read_declared_flag
from base.packages.skills import scan_tree
from base.packages.skills.names import display_name, match_key
from base.packages.skills.tree import Skill, flatten, identifier, target
from base.paths import repo_plugins_dir, repo_root, skills_dir


# meiva:link base/packages/docs/composer-commands.md
def load_skill_names(
    provider_roots: Sequence[Path] = (), *, home: Path, environ: Mapping[str, str]
) -> list[Skill]:
    from base.packages.extensions.install_registry import loadable_skill_names

    return flatten(
        scan_tree(
            skills_dir(home),
            loadable_skill_names(home=home, environ=environ),
            provider_roots,
        )
    )


# meiva:link base/packages/docs/composer-commands.md
def _commands_enabled(*, home: Path, environ: Mapping[str, str]) -> bool:
    from base.config.environment_read import environment_field_reader
    from base.host.env.dotenv_file import env_file_path, read_env_aliases

    # The cluster `.env` is read live so an edit applies without a restart; the process
    # environment wins over it, as everywhere else.
    environment = {**read_env_aliases(env_file_path(home)), **environ}
    flag = "agent.commands_enabled"
    return bool(read_declared_flag(flag, (flag,), environment_field_reader(environment)))


# meiva:link base/packages/docs/composer-commands.md
class Command(TypedDict):
    name: str
    description: str
    instruction_hint: str
    body: str
    skill_target: str | None


@dataclass(frozen=True)
class CommandSources:
    builtin_commands: Path
    user_commands: Path
    builtin_plugins: Path
    external_plugins: Path

    @classmethod
    def system(cls, *, home: Path) -> Self:
        return cls(
            builtin_commands=repo_root() / "meiva_builtins" / "commands",
            user_commands=home / "commands",
            builtin_plugins=repo_plugins_dir(),
            external_plugins=external_plugin_read_root(home=home),
        )


class CommandEnvironment(Protocol):
    def enabled(self) -> bool: ...

    def sources(self) -> CommandSources: ...


class _SystemCommandEnvironment:
    def __init__(self, home: Path, environ: Mapping[str, str]) -> None:
        self._home = home
        self._environ = environ

    def enabled(self) -> bool:
        return _commands_enabled(home=self._home, environ=self._environ)

    def sources(self) -> CommandSources:
        return CommandSources.system(home=self._home)


# meiva:link base/packages/docs/composer-commands.md
def command_dirs(
    skills: Sequence[Skill], *, sources: CommandSources
) -> list[tuple[Path, tuple[str, ...]]]:
    dirs: list[tuple[Path, tuple[str, ...]]] = [
        (sources.builtin_commands, ()),
        (sources.user_commands, ()),
    ]
    for base in (sources.builtin_plugins, sources.external_plugins):
        if base.is_dir():
            dirs.extend(
                (p / "commands", (p.name,))
                for p in sorted(base.iterdir())
                if p.is_dir() and not p.name.startswith((".", "_"))
            )
    for sk in skills:
        dirs.append((Path(sk["path"]) / "commands", (*sk["namespace"], sk["name"])))
    return dirs


# meiva:link base/packages/docs/composer-commands.md
def scan_dir(d: Path, base_ns: tuple[str, ...]) -> dict[str, Command]:
    out: dict[str, Command] = {}
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.md")):
        content = f.read_text(encoding="utf-8")
        if content.startswith("---\n"):
            try:
                fields, body = parse_frontmatter(content)
            except FrontmatterError as e:
                logger.warning("[commands] skip malformed {f}: {e}", f=f, e=e)
                continue
        else:
            fields, body = {}, content

        name = ":".join(display_name(seg) for seg in (*base_ns, f.stem))
        out[name] = {
            "name": name,
            "description": fields.get("description", ""),
            "instruction_hint": fields.get("instruction-hint") or fields.get("argument-hint", ""),
            "body": body.strip(),
            "skill_target": None,
        }
    return out


# meiva:link base/packages/docs/composer-commands.md
def skill_commands(skills: Sequence[Skill]) -> dict[str, Command]:
    out: dict[str, Command] = {}
    for sk in skills:
        ident = identifier(sk)
        out[ident] = {
            "name": ident,
            "description": sk["description"],
            "instruction_hint": "",
            "body": "",
            "skill_target": target(sk),
        }
    return out


# meiva:link base/packages/docs/composer-commands.md
def discover_commands(skills: Sequence[Skill], *, environment: CommandEnvironment) -> list[Command]:
    if not environment.enabled():
        return []
    out: dict[str, Command] = skill_commands(skills)
    for d, base_ns in command_dirs(skills, sources=environment.sources()):
        out.update(scan_dir(d, base_ns))
    return [out[name] for name in sorted(out)]


# meiva:link base/packages/docs/composer-commands.md
class Invocation(NamedTuple):
    command: Command
    typed_name: str
    argument: str


_INVOCATION = re.compile(r"(?:\A|(?<=\s))/(\S+)")


# meiva:link base/packages/docs/composer-commands.md
def split_commands(content: str, commands: Sequence[Command]) -> list[Invocation] | None:
    catalog = {match_key(c["name"]): c for c in commands}
    hits = [
        (m.start(), m.group(1), catalog[match_key(m.group(1))])
        for m in _INVOCATION.finditer(content)
        if match_key(m.group(1)) in catalog
    ]
    if not hits or hits[0][0] != 0:
        return None
    chain: list[Invocation] = []
    for i, (start, typed, cmd) in enumerate(hits):
        end = hits[i + 1][0] if i + 1 < len(hits) else len(content)
        chain.append(Invocation(cmd, typed, content[start + 1 + len(typed) : end].strip()))
    return chain


# meiva:link base/packages/docs/composer-commands.md
def _expand_one(inv: Invocation) -> str:
    name = inv.typed_name
    if inv.command["skill_target"]:
        out = (
            f"/{name} invokes the {name} skill. Find its SKILL.md path with "
            f"meiva.help(meiva.skills.{inv.command['skill_target']}), read that file and follow it "
            "for this task."
        )
    else:
        out = f"Command /{name}:\n{inv.command['body']}"
    if inv.argument:
        out += f"\nAdditional message: {inv.argument}"
    return out


# meiva:link base/packages/docs/composer-commands.md
def expand_command(content: str, commands: Sequence[Command]) -> str:
    if not content.startswith("/"):
        return content
    chain = split_commands(content, commands)
    if chain is None:
        return content
    return "\n\n".join(_expand_one(inv) for inv in chain)


# meiva:link base/packages/docs/composer-commands.md
@dataclass(frozen=True)
class CommandCatalog:
    skills: Callable[[], Sequence[Skill]]
    environment: CommandEnvironment

    @classmethod
    def system(
        cls, *, skills: Callable[[], Sequence[Skill]], home: Path, environ: Mapping[str, str]
    ) -> Self:
        return cls(skills=skills, environment=_SystemCommandEnvironment(home, environ))

    def discover(self) -> list[Command]:
        if not self.environment.enabled():
            return []
        return discover_commands(self.skills(), environment=self.environment)

    def expand(self, content: str) -> str:
        if not content.startswith("/"):
            return content
        return expand_command(content, self.discover())

    def expand_for_external(
        self,
        content: str,
        *,
        exclude: Collection[str] = ("compact",),
    ) -> str:
        if not content.startswith("/") or not self.environment.enabled():
            return content
        skills = self.skills()
        commands = discover_commands(skills, environment=self.environment)
        skill_paths = {match_key(identifier(sk)): Path(sk["path"]) for sk in skills}
        return expand_external_command(content, commands, skill_paths=skill_paths, exclude=exclude)


# meiva:link base/packages/docs/composer-commands.md
def _read_skill_body(skill_dir: Path) -> str:
    raw = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    try:
        _, body = parse_frontmatter(raw)
        return body.strip()
    except FrontmatterError:
        return raw.strip()


# meiva:link base/packages/docs/composer-commands.md
def _expand_one_external(inv: Invocation, skill_paths: Mapping[str, Path]) -> str:
    name = inv.typed_name
    if inv.command["skill_target"]:
        skill_dir = skill_paths.get(match_key(inv.command["name"]))
        if skill_dir is not None and (skill_dir / "SKILL.md").is_file():
            skill_body = _read_skill_body(skill_dir)
            out = (
                f"/{name} invokes the {name} skill (skill directory: {skill_dir}):\n\n{skill_body}"
            )
        else:
            out = f"/{name} invokes the {name} skill."
        if inv.argument:
            out += f"\n\nAdditional message: {inv.argument}"
        return out
    body = inv.command["body"]
    out = f"Command /{name}:\n{body}"
    if inv.argument:
        out += f"\nAdditional message: {inv.argument}"
    return out


# meiva:link base/packages/docs/composer-commands.md
def expand_external_command(
    content: str,
    commands: Sequence[Command],
    *,
    skill_paths: Mapping[str, Path] = {},
    exclude: Collection[str] = (),
) -> str:
    if not content.startswith("/"):
        return content
    excluded = {match_key(name) for name in exclude}
    filtered = (
        [c for c in commands if match_key(c["name"]) not in excluded] if excluded else commands
    )
    chain = split_commands(content, filtered)
    if chain is None:
        return content
    return "\n\n".join(_expand_one_external(inv, skill_paths) for inv in chain)
