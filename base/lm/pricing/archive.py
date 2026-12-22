# meiva:note
# The pricing archive as shipped with the package: the one read of its bytes, parsed by
# `parse_archive` in the package door.

from __future__ import annotations

import pkgutil

from base.lm.pricing import ModelPrice, PriceBook, parse_archive

__all__ = ["load_archive", "load_price_book"]


def load_archive() -> dict[str, ModelPrice]:
    data = pkgutil.get_data("base.lm.pricing", "pricing_catalog_archive.json")
    if data is None:
        raise FileNotFoundError("pricing_catalog_archive.json is missing from base.lm.pricing")
    return parse_archive(data)


def load_price_book() -> PriceBook:
    """The one price lookup: the Meiva Harness catalog and Host accounting both use it."""
    return PriceBook(load_archive())
