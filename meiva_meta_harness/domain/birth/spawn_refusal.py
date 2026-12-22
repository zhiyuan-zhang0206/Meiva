"""A new Agent that the asked machine will not create, with the reason its creator reads."""

from __future__ import annotations


class SpawnRefusedError(ValueError): ...
