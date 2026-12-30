"""Bounded OrderedDict LRU cache helpers."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any


MISSING = object()


def lru_get(cache: OrderedDict[Any, Any], key: Any, default: Any = MISSING) -> Any:
    """Fetch ``key`` from an OrderedDict and promote it to MRU when present."""
    if key in cache:
        cache.move_to_end(key)
        return cache[key]
    return default


def lru_set(cache: OrderedDict[Any, Any], key: Any, val: Any, maxsize: int) -> None:
    """Insert or update ``key`` as MRU and evict oldest entries beyond ``maxsize``."""
    cache[key] = val
    cache.move_to_end(key)
    limit = max(1, int(maxsize))
    while len(cache) > limit:
        cache.popitem(last=False)
