# meiva:note
# A module this process has already imported. Two states can be in
# `sys.modules` without being usable: the module never loaded (None) and the module
# another thread is still executing, whose attributes do not exist yet — touching one
# raises "partially initialized module ... has no attribute", which reads like a
# circular import but is a concurrent one. Only the second is skipped, because a
# module that has not finished importing has created no sink to quiesce.
# A module that finished importing and no longer owns an attribute the caller reads
# stays an AttributeError: swallowing it would silently stop closing
# the pool the previous test left behind.
# meiva:link tests/fixtures/docs/native-provisioning.md
from __future__ import annotations

import sys
from types import ModuleType

from base.log import logger


def loaded_module(module_name: str) -> ModuleType | None:
    module = sys.modules.get(module_name)
    if module is None:
        return None
    spec: object = getattr(module, "__spec__", None)
    if spec is not None and bool(getattr(spec, "_initializing", False)):
        logger.debug("{} is still importing; skipping read", module_name)
        return None
    return module
