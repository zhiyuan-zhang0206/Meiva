# meiva:note
# Plugin access to declared, non-sensitive core configuration flags.
#
# Plugins declare their Core dependencies in ``default_config.py`` ``contribute()``:
#
#     def contribute() -> PluginContributions:
#         return PluginContributions(
#             flags=("daemon.health_probe_agent_min",)
#         )
#
# Config-face admission and SDK installation validate every declared key. Services
# read from the declaration itself, without a second process-wide registry:
#
#     from base.packages.plugins.flags import read_declared_flag
#
#     agent_min = read_declared_flag(
#         "daemon.health_probe_agent_min", contribute().flags, read_field
#     )
#
# Declaration is mandatory: ``read_declared_flag`` rejects a key absent from the
# supplied declaration. Keys are fully qualified as ``<domain>.<field>``. The namespace is
# every non-sensitive core Settings field; secrets remain in their existing secret
# channels and are never flags.
#
# The caller's root supplies the field reader (``base.config.environment_read.
# environment_field_reader(environment)``): the value comes from the environment the root
# holds, never from process-global configuration.

from collections.abc import Callable

from base.host.env.config_lite_table import FIELD_DOMAINS, SENSITIVE_FIELDS
from base.packages.plugins.plugin_errors import (
    PluginFlagError as PluginFlagError,
)
from base.packages.plugins.plugin_errors import (
    UndeclaredFlag as UndeclaredFlag,
)
from base.packages.plugins.plugin_errors import (
    UnknownFlag as UnknownFlag,
)

_DOMAIN_ATTRS: frozenset[str] = frozenset(FIELD_DOMAINS.values())


def read_declared_flag(
    key: str, flags: tuple[str, ...], read_field: Callable[[str, str], object]
) -> object:
    """Read a service's explicit pure-face Core dependency without an SDK registry.

    ``read_field(domain, field)`` is the caller's reader over the environment it holds.
    Secrets remain resources.
    """
    for declared in flags:
        validate_flag_key(declared)
    if key not in flags:
        raise UndeclaredFlag(f"core flag {key!r} is absent from the pure config declaration")
    domain, field = key.split(".")
    return read_field(domain, field)


# meiva:note
# Validate one fully qualified, non-sensitive Settings key and return it. The key names a live
# Settings domain and field, so the namespace check reads the generated lite index here (a
# non-strict module) rather than from the strict error module that only raises.
def validate_flag_key(key: str) -> str:
    if not isinstance(key, str) or key.count(".") != 1:
        raise UnknownFlag(f"unknown plugin flag {key!r}: flags must use exactly <domain>.<field>.")
    domain, field = key.split(".")
    if not domain or not field:
        raise UnknownFlag(f"unknown plugin flag {key!r}: flags must use exactly <domain>.<field>.")
    if domain not in _DOMAIN_ATTRS:
        raise UnknownFlag(f"unknown plugin flag {key!r}: {domain!r} is not a Settings domain.")
    if FIELD_DOMAINS.get(field) != domain:
        raise UnknownFlag(
            f"unknown plugin flag {key!r}: {field!r} is not a field in the {domain!r} domain."
        )
    if field in SENSITIVE_FIELDS:
        raise UnknownFlag(f"unknown plugin flag {key!r}: secrets are not flags.")
    return key
