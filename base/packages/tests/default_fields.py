"""Cluster-default config field values for model-resolution tests."""

from base.config import field_domain
from base.config.environment_read import environment_field_reader

__all__ = ["default_field"]

_read_default = environment_field_reader({})


# meiva:note
# The value a registered config field has when the environment sets nothing: the "explicit" input a
# model-resolution test hands to `resolve_setting`, built from an empty environment rather than
# from the process-global settings.
def default_field(name: str) -> object:
    return _read_default(field_domain(name), name)
