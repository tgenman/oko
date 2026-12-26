"""The stored subscription fields shared by reader projections."""

import json
from typing import Any

from oko.storage.database import Row
from oko.storage.rows import FEED_FIELDS


def feed_facts(row: Row) -> dict[str, Any]:
    """Select reader fields explicitly and normalize their saved values."""
    feed = {name: row[name] for name in FEED_FIELDS}
    if isinstance(feed['original_urls'], str):
        feed['original_urls'] = json.loads(feed['original_urls'])
    feed['public_ai'] = None if feed['public_ai'] is None else bool(feed['public_ai'])
    return feed
