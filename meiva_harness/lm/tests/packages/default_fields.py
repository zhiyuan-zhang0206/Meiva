"""Agent setting defaults for model-resolution tests."""

from base.host.env.agent_slices import setting_default

__all__ = ["default_field"]


# meiva:note
# The owner default of one agent setting: the "explicit" input a model-resolution test hands to
# `resolve_setting` when nothing pins it.
def default_field(name: str) -> object:
    return setting_default(name)
