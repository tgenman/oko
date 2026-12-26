"""Durable YouTube caption admission state, owned by Store."""

from oko.storage.database import expect_row, Row
from datetime import datetime, timezone
import json
import math
from oko.storage.reading import reading_value, reader_wall
import os
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Any

from oko.collection.youtube.access import proxy_settings

if TYPE_CHECKING:
    from oko.storage.store import Store


def readable_timestamp(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return False
    try:
        datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return False
    return True


class YouTubeAccess:
    interval = 10.0

    def __init__(self, store: 'Store') -> None:
        self.store = store
        self.db = store.db
        self.path = store.root / 'youtube-proxy.json'

    @reading_value
    def config(self) -> dict[str, str]:
        default = dict(mode='direct', address='', username='', password='')
        if not self.path.exists():
            return default
        return proxy_settings(json.loads(self.path.read_text()), default)

    def configure(self, body: Any) -> None:
        config = proxy_settings(body, self.config())
        descriptor, filename = tempfile.mkstemp(prefix='.youtube-proxy-', dir=self.store.root)
        try:
            with os.fdopen(descriptor, 'w') as stream:
                json.dump(config, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(filename, self.path)
        finally:
            Path(filename).unlink(missing_ok=True)

    def status(self, wall: float) -> dict[str, Any]:
        wall = reader_wall(wall)
        config = self.config()
        row = self._limits()
        blocked_known = readable_timestamp(row['blocked_until'])
        next_known = readable_timestamp(row['next_at'])
        paused = not blocked_known or row['blocked_until'] > wall
        next_value = max(row['next_at'], row['blocked_until']) if blocked_known and next_known else float('inf')
        return dict(
            mode=config['mode'],
            address=config['address'],
            has_username=bool(config['username']),
            has_password=bool(config['password']),
            paused=paused,
            next_at=next_value,
            strikes=row['strikes'],
            reason='YouTube ограничил получение субтитров' if paused else '',
        )

    @reading_value
    def _limits(self) -> Row:
        row = self.db.execute('SELECT * FROM youtube_access WHERE id = 1').fetchone()
        assert row is not None
        return row

    def ready_at(self) -> float:
        row = self._limits()
        if not readable_timestamp(row['next_at']) or not readable_timestamp(row['blocked_until']):
            return float('inf')
        return float(max(row['next_at'], row['blocked_until']))

    def blocked_since(self) -> float | None:
        value = self._limits()['blocked_since']
        return float(value) if readable_timestamp(value) else None

    def start(self, wall: float) -> None:
        if not self.db.transaction_depth:
            raise RuntimeError('YouTube admission requires an owning transaction')
        self.db.execute('UPDATE youtube_access SET next_at = %s WHERE id = 1', (wall + self.interval,))

    def blocked(self, wall: float, retry_after: float) -> None:
        if not self.db.transaction_depth:
            raise RuntimeError('YouTube admission requires an owning transaction')
        row = expect_row(
            self.db.execute('SELECT strikes, blocked_until FROM youtube_access WHERE id = 1 FOR UPDATE').fetchone()
        )
        strikes = None if row['strikes'] is None else min(6, row['strikes'] + 1)
        delay = 21600 if strikes is None else min(900 * 2 ** (strikes - 1), 21600)
        until = wall + max(delay, retry_after)
        if strikes is None:
            until = (
                max(until, row['blocked_until']) if readable_timestamp(row['blocked_until']) else row['blocked_until']
            )
        self.db.execute(
            """UPDATE youtube_access SET strikes=%s,blocked_until=%s,
            blocked_since=CASE WHEN blocked_until>%s THEN coalesce(blocked_since,%s) ELSE %s END WHERE id=1""",
            (strikes, until, wall, wall, wall),
        )

    def completed(self) -> None:
        if not self.db.transaction_depth:
            raise RuntimeError('YouTube admission requires an owning transaction')
        self.db.execute('UPDATE youtube_access SET strikes=0,blocked_until=0,blocked_since=NULL WHERE id=1')
