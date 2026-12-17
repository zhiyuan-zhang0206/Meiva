# meiva:note
# Field reads over one supplied environment, without a configuration owner.
#
# A root that holds its environment (`boot_process_environment`, or a mapping it assembled for a
# child) reads a registered field by domain and name through the domain's own model, validated from
# that mapping only (`EnvSettings.from_environment`). Each domain is built once, on its first read,
# so a field of one domain never validates another. Values in, a reader out.

from __future__ import annotations

from collections.abc import Callable, Mapping

from base.config.base import EnvSettings
from base.config.config_registry import domain_model_classes
from base.host.boundary.untyped import object_mapping

__all__ = ["environment_field_reader", "field_defaults"]


def environment_field_reader(environment: Mapping[str, str]) -> Callable[[str, str], object]:
    values = dict(environment)
    built: dict[str, EnvSettings] = {}

    def read(domain: str, name: str) -> object:
        model = built.get(domain)
        if model is None:
            model_class = domain_model_classes()[domain]
            if not issubclass(model_class, EnvSettings):
                raise TypeError(f"config domain {domain!r} is not an EnvSettings sub-model")
            model = built[domain] = model_class.from_environment(values)
        if name not in type(model).model_fields:
            raise KeyError(f"config domain {domain!r} has no field {name!r}")
        return object_mapping(model.model_dump(include={name}))[name]

    return read


# meiva:note
# The code default of each named field (field name to its domain): the same reads over an empty
# environment, so no `.env` and no process variable reaches them.
def field_defaults(fields: Mapping[str, str]) -> dict[str, object]:
    read = environment_field_reader({})
    return {name: read(domain, name) for name, domain in fields.items()}
