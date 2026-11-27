"""Search results kept in memory so Download does not query the database again.

Each search is stored under a random id. An entry is removed when it is older
than SEARCH_CACHE_TTL_SECONDS (counted from the search, not from its last use),
or when MAX_STORED_SEARCHES is reached and it is the oldest. A download job
takes its own reference to the rows, so removing an entry never affects a
download that has already started.
"""
from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from .config import get_settings


@dataclass(frozen=True)
class CachedSearch:
    environment: str
    rows: list[dict[str, Any]]
    created_at: float


_entries: OrderedDict[str, CachedSearch] = OrderedDict()
_lock = threading.Lock()


def _purge_expired(now: float, ttl: int) -> None:
    # Entries are in insertion order, so the expired ones are at the front.
    while _entries:
        search_id, entry = next(iter(_entries.items()))
        if now - entry.created_at < ttl:
            break
        del _entries[search_id]


def store_search(
    environment: str, rows: list[dict[str, Any]], replaces: str | None = None
) -> str:
    """Save rows and return their id; `replaces` is the tab's previous search."""
    settings = get_settings()
    now = time.monotonic()
    search_id = uuid.uuid4().hex
    with _lock:
        if replaces:
            _entries.pop(replaces, None)
        _purge_expired(now, settings.search_cache_ttl_seconds)
        while len(_entries) >= settings.max_stored_searches:
            _entries.popitem(last=False)
        _entries[search_id] = CachedSearch(environment, rows, now)
    return search_id


def drop_search(search_id: str | None) -> None:
    if search_id:
        with _lock:
            _entries.pop(search_id, None)


def get_search(search_id: str) -> CachedSearch | None:
    settings = get_settings()
    with _lock:
        _purge_expired(time.monotonic(), settings.search_cache_ttl_seconds)
        return _entries.get(search_id)


def clear() -> None:
    with _lock:
        _entries.clear()
