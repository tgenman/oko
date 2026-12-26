"""Transitional status revision, library identity and membership notifications.

The card list and individual materials are read directly.
"""

import json
import uuid
from collections.abc import Callable
from typing import Any

from oko.storage.database import Connection, Row, expect_row
from oko.storage.reader_status import changed as status_changed
from oko.storage.snapshot import reader_now, reader_wall


class ReaderVersions:
    def __init__(self, db: Connection, clock: Callable[[], float], wall_clock: Callable[[], float]) -> None:
        self.db, self.clock, self.wall_clock = db, clock, wall_clock
        with self.db:
            self.db.execute(
                "INSERT INTO state(key,value) VALUES ('storage-id',%s) ON CONFLICT DO NOTHING",
                (json.dumps(str(uuid.uuid4())),),
            )
        identity = json.loads(
            expect_row(self.db.execute("SELECT value FROM state WHERE key='storage-id'").fetchone())[0]
        )
        if not isinstance(identity, str):
            raise ValueError('Invalid storage identity')
        uuid.UUID(identity)
        self.identity = identity

    def memberships_changed(self, identities: list[str]) -> None:
        ordered = sorted(set(identities))
        if not ordered:
            return

        status_changed(self.db)

    def version(self, kind: str, identity: str) -> Row | None:
        if (kind, identity) != ('status', 'runtime'):
            return None
        return self.db.execute(
            "SELECT (value::jsonb->>'version')::bigint AS version, (value::jsonb->>'changed')::double precision AS changed FROM state WHERE key='reader-status-revision'"
        ).fetchone()

    def time_boundaries(self) -> tuple[Any, ...]:
        wall = reader_wall(self.wall_clock())
        row = self.db.execute(
            """SELECT
            (SELECT next FROM jobs WHERE status='pending' AND kind IN ('fetch','filter','theses') AND next>%s ORDER BY next LIMIT 1),
            (SELECT blocked_until FROM youtube_access WHERE id=1 AND blocked_until>%s),
            (SELECT greatest(next_at,blocked_until) FROM youtube_access WHERE id=1 AND greatest(next_at,blocked_until)>%s),
            (SELECT jsonb_build_array(next_at,blocked_until,blocked_since,strikes) FROM youtube_access WHERE id=1),
            (SELECT coalesce(jsonb_agg(jsonb_build_array(key,value) ORDER BY key),'[]'::jsonb)
             FROM state WHERE key='work-enabled' OR key='processor:codex' OR key LIKE 'feed-status:%%')""",
            (
                reader_now(self.clock()),
                wall,
                wall,
            ),
        ).fetchone()
        return (row[0], row[1], row[2], row[3], row[4]) if row else (None, None, None, None, None)

    def check_connection(self) -> None:
        self.db.execute('SELECT 1')
