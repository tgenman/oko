"""Durable, bounded collection attempts; independent of processing and read sync."""

import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from oko.diagnostics import redact
from oko.domain.job import TELEGRAM_ONLY
from oko.storage.database import Connection
from oko.storage.transaction import lock_graph, require_transaction
from oko.storage.work import transitions


def timestamp(value: float | None) -> str | None:
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace('+00:00', 'Z') if value is not None else None


def clipped(value: str, limit: int) -> tuple[str, bool]:
    raw = redact(value).encode('utf-8')
    return raw[:limit].decode('utf-8', errors='ignore'), len(raw) > limit


class CollectionStatus:
    def __init__(self, db: Connection, wall: Callable[[], float]) -> None:
        self.db, self.wall = db, wall

    def read(self, job: int) -> dict[str, Any]:
        row = self.db.execute('SELECT collection_attempt FROM jobs WHERE id = %s', (job,)).fetchone()
        return dict(row[0]) if row and row[0] is not None else {}

    def start(self, job: Any, feed: str) -> dict[str, Any]:
        require_transaction(self.db)
        previous = self.read(job.id)
        data = dict(
            operation_id=f'{job.kind}:{job.item}',
            attempt_id=f'{job.id}:{job.generation}',
            kind=job.kind,
            started_at=self.wall(),
            finished_at=None,
            elapsed_seconds=0.0,
            last_error=previous.get('last_error'),
        )
        self._write(job.id, feed, data)
        return data

    def _write(self, job: int, feed: str, data: dict[str, Any]) -> None:
        lock_graph(self.db)
        changed = transitions.save_attempt(self.db, feed, json.dumps(data), job)
        if not changed.rowcount:
            raise LookupError('Collection job no longer exists')

    def finish(
        self,
        job: Any,
        feed: str,
        data: dict[str, Any],
        elapsed: float,
        observation: dict[str, Any],
        *,
        completed: bool = False,
    ) -> None:
        require_transaction(self.db)
        data.update(finished_at=self.wall(), elapsed_seconds=elapsed)
        done = completed
        reason = None
        if not completed:
            row = self.db.execute('SELECT * FROM jobs WHERE id = %s', (job.id,)).fetchone()
            if row is None or row['generation'] != job.generation:
                return
            reason = row['reason_message']
            done = row['status'] == 'done'
            completed = (
                row['status'] == 'unavailable'
                and row['reason_code'] == TELEGRAM_ONLY
                or done
                and (not reason or job.kind == 'download_media' and row['reason_code'] == 'subtitles_absent')
            )
        failure = bool(observation.get('error')) or bool(observation['requests'])
        if failure:
            details = observation.get('error') or {}
            message = details.get('message') or reason or ''
            trace = details.get('traceback', '')
            kind = details.get('error_type', '')
            message, message_cut = clipped(message, 16384)
            trace, trace_cut = clipped(trace, 65536)
            requests = observation['requests'][:100]
            data['last_error'] = dict(
                attempt_id=data['attempt_id'],
                operation_id=data['operation_id'],
                occurred_at=timestamp(self.wall()),
                error_type=redact(kind),
                message=message,
                traceback=trace,
                source=details.get('origin', 'server'),
                message_truncated=message_cut,
                traceback_truncated=trace_cut,
                resolved=completed,
                requests=requests,
                request_count=observation['request_count'],
            )
        elif done and data.get('last_error'):
            data['last_error']['resolved'] = True
        if not done or not completed:
            self._write(job.id, feed, data)
        result_row = self.db.execute('SELECT last_collection_result FROM feeds WHERE id = %s', (feed,)).fetchone()
        if result_row is None:
            raise LookupError('Collection feed no longer exists')
        result = dict(result_row[0])
        if completed:
            result.update(success_at=self.wall(), duration=data['elapsed_seconds'])
        if data.get('last_error') and (
            not result.get('last_error') or data['last_error']['occurred_at'] >= result['last_error']['occurred_at']
        ):
            result['last_error'] = data['last_error']
        if completed and result.get('last_error'):
            # Only a retry of the same operation resolves its error.
            if result['last_error']['operation_id'] == data['operation_id']:
                result['last_error']['resolved'] = True
        self.db.execute('UPDATE feeds SET last_collection_result=%s::jsonb WHERE id=%s', (json.dumps(result), feed))
        # Completed operations need only the single latest per-feed result.
        transitions.clear_attempts(self.db, feed)
        self._bound(feed)

    def _bound(self, feed: str) -> None:
        rows = self.db.execute(
            'SELECT id, collection_attempt FROM jobs WHERE feed_id=%s AND collection_attempt IS NOT NULL', (feed,)
        ).fetchall()
        attempts = [(row['id'], dict(row['collection_attempt'])) for row in rows]
        result_row = self.db.execute('SELECT last_collection_result FROM feeds WHERE id=%s', (feed,)).fetchone()
        result = dict(result_row[0]) if result_row else {}
        errors = [data['last_error'] for _, data in attempts if data.get('last_error')]
        if result.get('last_error'):
            errors.append(result['last_error'])
        unique = {error['attempt_id']: error for error in errors}
        requests = sorted(
            ((error['attempt_id'], request) for error in unique.values() for request in error['requests']),
            key=lambda value: value[1]['last_at'],
            reverse=True,
        )[:100]
        retained: dict[str, list[dict[str, Any]]] = {}
        for attempt, request in requests:
            retained.setdefault(attempt, []).append(request)
        for error in errors:
            error['requests'] = retained.get(error['attempt_id'], [])
        for job, data in attempts:
            self._write(job, feed, data)
        if result:
            self.db.execute('UPDATE feeds SET last_collection_result=%s::jsonb WHERE id=%s', (json.dumps(result), feed))

    def interrupt(self, job: Any, feed: str, data: dict[str, Any], elapsed: float) -> None:
        # Cleanup may have removed a cancelled job while its worker was still
        # unwinding. There is no longer an attempt to record in that case.
        if self.db.execute('SELECT 1 FROM jobs WHERE id=%s', (job.id,)).fetchone() is None:
            return
        data.update(finished_at=self.wall(), elapsed_seconds=elapsed)
        self._write(job.id, feed, data)
