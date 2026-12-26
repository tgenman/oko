"""Transitional status revision, library identity and membership notifications.

The card list and individual materials are read directly.
"""

from oko.storage.database import expect_row, Row
import json
import uuid
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from oko.storage.store import Store


class ReaderVersions:
    def __init__(self, store: 'Store') -> None:
        self.store, self.db = store, store.db
        self._next_action_cleanup = float('-inf')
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
        from oko.storage.reader_status import changed as status_changed

        status_changed(self.db)

    def version(self, kind: str, identity: str) -> Row | None:
        if (kind, identity) != ('status', 'runtime'):
            return None
        return self.db.execute(
            "SELECT (value::jsonb->>'version')::bigint AS version, (value::jsonb->>'changed')::double precision AS changed FROM state WHERE key='reader-status-revision'"
        ).fetchone()

    def history_versions(self) -> list[Any]:
        row = self.db.execute("""WITH versions AS (
            SELECT h.feed, 'history:'||h.xmin::text||':owner:'||CASE WHEN f.id IS NULL THEN 'missing' ELSE 'present' END||':run:'||coalesce(f.initial_history_run,'') AS revision
                FROM initial_history h LEFT JOIN feeds f ON f.id=h.feed
            UNION ALL
            SELECT f.id, 'missing' FROM feeds f
                WHERE NOT EXISTS (SELECT 1 FROM initial_history h WHERE h.feed=f.id)
                  AND (f.initial_history_expected OR EXISTS (SELECT 1 FROM history_members m WHERE m.feed=f.id))
            UNION ALL
            SELECT DISTINCT m.feed, 'invalid-outcome' FROM history_members m
                WHERE m.outcome IS NULL OR m.outcome NOT IN ('pending','retrying','unavailable','loaded','incomplete','viewed')
            UNION ALL
            SELECT f.id, 'deferred' FROM feeds f WHERE NOT f.deleted
                AND EXISTS (SELECT 1 FROM history_deferred_events e WHERE e.feed=f.id)
            UNION ALL
            SELECT m.feed, 'invalid-error:'||m.xmin::text||':'||j.xmin::text
                FROM history_members m JOIN jobs j ON j.item=m.item AND j.kind='fetch'
                WHERE m.item='' AND m.outcome IN ('retrying','unavailable') AND j.reason_message IS NOT NULL
        ) SELECT coalesce(jsonb_agg(jsonb_build_array(feed,revision) ORDER BY feed,revision),'[]'::jsonb) FROM versions""").fetchone()
        return row[0] if row else []

    def time_boundaries(self) -> tuple[Any, ...]:
        from oko.storage.reading import reader_now, reader_wall

        wall = reader_wall(self.store.wall_clock())
        row = self.db.execute(
            """SELECT
            (SELECT next FROM jobs WHERE status='pending' AND kind IN ('fetch','filter','theses') AND next>%s ORDER BY next LIMIT 1),
            (SELECT blocked_until FROM youtube_access WHERE id=1 AND blocked_until>%s),
            (SELECT greatest(next_at,blocked_until) FROM youtube_access WHERE id=1 AND greatest(next_at,blocked_until)>%s),
            (SELECT jsonb_build_array(next_at,blocked_until,strikes) FROM youtube_access WHERE id=1),
            (SELECT coalesce(jsonb_agg(jsonb_build_array(key,value) ORDER BY key),'[]'::jsonb)
             FROM state WHERE key='work-enabled' OR key='processor:codex' OR key LIKE 'feed-status:%%')""",
            (
                reader_now(self.store.clock()),
                wall,
                wall,
            ),
        ).fetchone()
        return (row[0], row[1], row[2], row[3], row[4]) if row else (None, None, None, None, None)

    def advance(self, now: float | None = None, wall: float | None = None) -> None:
        now = self.store.clock() if now is None else now
        wall = self.store.wall_clock() if wall is None else wall
        # The only database access of a paused reader: a lost connection must still stop the process.
        self.db.execute('SELECT 1')
        if now >= self._next_action_cleanup:
            with self.db:
                self.store.problems.cleanup_receipts(wall - 86400)
            self._next_action_cleanup = now + 60
