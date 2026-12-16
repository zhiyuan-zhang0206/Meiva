"""The errors plugin and core metric registration raises.

They live apart from `plugin_metrics` so `logql` can raise them without importing the registry
module that calls it.
"""

from __future__ import annotations


class PluginMetricError(Exception):
    """Root of plugin-metric register / validate failures."""


class InvalidMetricQuery(PluginMetricError):  # noqa: N818
    """A query template failed its dialect's safety validation."""
