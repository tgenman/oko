"""Durable initial-history selection, independent from processing and reading."""

from oko.storage.database import Database, Row
from oko.storage.source_configuration import changed as source_changed
from oko.storage.reader_status import changed as status_changed
import json
import secrets
from typing import Any, Literal

from oko.collection.telegram.contracts import HistorySelection

from pydantic import BaseModel, ConfigDict, Field, field_validator


class InitialHistory(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    mode: Literal['count'] = 'count'
    count: int = Field(default=20, ge=1, lt=10**4096)

    @field_validator('count', mode='before')
    @classmethod
    def exact_integer(cls, value: Any) -> Any:
        # Browsers transport integers beyond JSON's exact range as decimal text.
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            return int(value)
        return value


class History:
    def __init__(self, db: Database) -> None:
        self.db = db

    def _configuration_changed(self) -> None:
        source_changed(self.db)
        status_changed(self.db)

    def telegram_state(self, feed: str, progress: HistorySelection) -> None:
        if self.db.execute(
            """UPDATE initial_history SET warnings=%s::jsonb,discovery_error=%s,discovery_retry_at=%s
               WHERE feed=%s AND NOT cancelled""",
            (json.dumps(list(progress.warnings)), progress.error, progress.retry_at, feed),
        ).rowcount:
            status_changed(self.db)

    def discovery_state(self, feed: str, cursor: dict[str, Any]) -> None:
        warnings = cursor.get('warnings')
        if self.db.execute(
            """UPDATE initial_history SET warnings=coalesce(%s::jsonb,warnings),
                discovery_error=%s, stop_reason=coalesce(%s,stop_reason), discovery_retry_at=%s,
                waiting=%s::int::boolean, requests=coalesce(%s,requests) WHERE feed=%s AND NOT cancelled""",
            (
                json.dumps(warnings) if warnings is not None else None,
                cursor.get('history_error'),
                cursor.get('stop_reason'),
                cursor.get('history_retry_at'),
                int(cursor.get('history_waiting', False)),
                cursor.get('history_requests'),
                feed,
            ),
        ).rowcount:
            status_changed(self.db)

    def configure(self, feed: str, selection: InitialHistory, *, restore: bool = False, backfill: bool = False) -> None:
        self.db.execute(
            """INSERT INTO initial_history(feed,requested,run,restore_unread,scan_complete)
               VALUES (%s,%s,%s,%s::int::boolean,%s)""",
            (feed, selection.count, secrets.token_hex(16), int(restore), not backfill),
        )
        self._configuration_changed()

    def start(self, feed: str, selection: InitialHistory, *, restore: bool = False) -> dict[str, Any]:
        current = None if restore else self.status(feed)
        if current and current['state'] not in ('done', 'cancelled'):
            raise ValueError('Сначала остановите текущую загрузку истории')
        self.db.execute('DELETE FROM history_members WHERE feed=%s', (feed,))
        self.db.execute('DELETE FROM initial_history WHERE feed=%s', (feed,))
        self.configure(feed, selection, restore=restore, backfill=True)
        return self._required(feed)

    def cancel(self, feed: str) -> dict[str, Any]:
        if self.db.execute(
            """UPDATE initial_history SET cancelled=true,waiting=false,stop_reason='cancelled',paused=1
            WHERE feed=%s AND NOT cancelled""",
            (feed,),
        ).rowcount:
            self._configuration_changed()
        return self._required(feed)

    def enroll(self, feed: str, items: list[str], complete: bool) -> None:
        if (
            items
            and self.db.execute(
                """INSERT INTO history_members(feed,item)
               SELECT %s,unnest(%s::text[]) ON CONFLICT DO NOTHING""",
                (feed, sorted(set(items))),
            ).rowcount
        ):
            status_changed(self.db)
        if self.db.execute(
            """UPDATE initial_history SET frozen=1,scan_complete=%s
               WHERE feed=%s AND (frozen<>1 OR scan_complete<>%s)""",
            (complete, feed, complete),
        ).rowcount:
            self._configuration_changed()

    def pause(self, feed: str, paused: bool) -> None:
        """Control discovery without reading publication progress."""
        if paused:
            changed = self.db.execute(
                'UPDATE initial_history SET paused=1 WHERE feed=%s AND NOT cancelled AND paused=0', (feed,)
            )
        else:
            changed = self.db.execute(
                """UPDATE initial_history SET paused=0,
                    resume=resume+CASE WHEN stop_reason IS NULL THEN 1 ELSE 0 END,
                    waiting=CASE WHEN stop_reason IS NULL THEN false ELSE waiting END,
                    discovery_error=CASE WHEN stop_reason IS NULL THEN NULL ELSE discovery_error END
                   WHERE feed=%s AND NOT cancelled AND (paused=1 OR stop_reason IS NULL)""",
                (feed,),
            )
        if changed.rowcount:
            self._configuration_changed()

    def selections(self, feeds: list[str]) -> dict[str, dict[str, Any]]:
        """Configuration consumed by source adapters, without reader progress."""
        if not feeds:
            return {}
        rows = self.db.execute(
            'SELECT feed,requested,run,paused,cancelled,resume FROM initial_history WHERE feed=ANY(%s)', (feeds,)
        )
        return {row['feed']: dict(self._controls(row), count=int(row['requested'])) for row in rows}

    @staticmethod
    def _controls(row: Row) -> dict[str, Any]:
        result: dict[str, Any] = dict(paused=bool(row['paused']), cancelled=row['cancelled'], resume=row['resume'])
        if row['run'] != 'initial':
            result['run'] = row['run']
        return result

    def discovery_token(self, feed: str) -> dict[str, Any] | None:
        """Only a new run or a control command supersedes an in-flight page."""
        row = self.db.execute(
            'SELECT run,paused,cancelled,resume FROM initial_history WHERE feed=%s FOR UPDATE', (feed,)
        ).fetchone()
        return self._controls(row) if row else None

    def _required(self, feed: str) -> dict[str, Any]:
        result = self.status(feed)
        if result is None:
            raise ValueError('История не настроена')
        return result

    def status(self, feed: str) -> dict[str, Any] | None:
        return self.statuses([feed]).get(feed)

    def statuses(self, feeds: list[str]) -> dict[str, dict[str, Any]]:
        if not feeds:
            return {}
        rows = self.db.execute('SELECT * FROM initial_history WHERE feed=ANY(%s)', (feeds,)).fetchall()
        if not rows:
            return {}
        counts: dict[str, dict[str, int]] = {}
        errors: dict[str, list[dict[str, Any]]] = {}
        for row in self.db.execute(
            """WITH members AS (
                SELECT feed,item FROM history_members WHERE feed=ANY(%s)
            ), inputs AS (
                SELECT item,item AS publication FROM members
                UNION
                SELECT m.item,l.target_publication_id FROM members m
                JOIN publication_links l ON l.source_publication_id=m.item
            ), facts AS MATERIALIZED (
                SELECT i.item,i.publication,p.viewed,p.content ? 'blocks' AS saved,
                       j.status,j.reason_message,
                       j.status IN ('pending','running','blocked','failed','unavailable')
                       OR j.reason_message IS NOT NULL
                       OR EXISTS (SELECT FROM media_files f WHERE f.publication_id=i.publication AND f.status<>'ready')
                       OR p.content @? '$.blocks[*] ? (@.type == "external_media" &&
                                   (@.kind == "web" || @.reason == "public_preview_unavailable"))' AS incomplete
                FROM inputs i
                -- Keep TOAST reads behind the lookup by ID, even in a large catalog.
                JOIN LATERAL (SELECT content,viewed FROM publications WHERE id=i.publication OFFSET 0) p ON true
                LEFT JOIN jobs j ON j.kind='fetch' AND j.item=i.publication
            ), incomplete AS (
                SELECT DISTINCT item FROM facts WHERE NOT saved OR incomplete
            ), progress AS (
                SELECT m.feed,m.item,f.reason_message,
                    CASE WHEN f.saved THEN
                        CASE WHEN missing.item IS NULL THEN 'loaded' ELSE 'incomplete' END
                    WHEN f.status IN ('failed','unavailable') THEN 'unavailable'
                    WHEN f.viewed THEN 'viewed'
                    WHEN f.status IN ('pending','running','blocked') AND f.reason_message IS NOT NULL THEN 'retrying'
                    ELSE 'pending' END AS outcome
                FROM members m JOIN facts f ON f.item=m.item AND f.publication=m.item
                LEFT JOIN incomplete missing ON missing.item=m.item)
            SELECT feed,outcome,count(*) AS n,
                jsonb_agg(jsonb_build_object('item',item,'message',reason_message) ORDER BY item)
                    FILTER (WHERE outcome IN ('retrying','unavailable') AND reason_message IS NOT NULL) AS errors
            FROM progress GROUP BY feed,outcome ORDER BY feed,outcome""",
            (feeds,),
        ):
            counts.setdefault(row['feed'], {})[row['outcome']] = row['n']
            errors.setdefault(row['feed'], []).extend(row['errors'] or [])
        return {
            row['feed']: self._status(row, counts.get(row['feed'], {}), errors.get(row['feed'], [])) for row in rows
        }

    @staticmethod
    def _status(row: Row, counts: dict[str, int], errors: list[dict[str, Any]]) -> dict[str, Any]:
        result = {
            field: row[field]
            for field in (
                'requests',
                'warnings',
                'waiting',
                'discovery_error',
                'discovery_retry_at',
                'stop_reason',
            )
        }
        result.update(History._controls(row))
        result['count'] = int(row['requested'])
        result['count_text'] = str(result['count'])
        loaded = counts.get('loaded', 0) + counts.get('incomplete', 0)
        result.update(
            loaded=loaded,
            viewed=counts.get('viewed', 0),
            incomplete=counts.get('incomplete', 0),
            available=sum(counts.values()),
            frozen=bool(row['frozen'] and row['scan_complete']),
        )
        result['retrying'] = counts.get('retrying', 0)
        result['unavailable'] = counts.get('unavailable', 0)
        result['errors'] = errors
        result['scan_complete'] = bool(row['scan_complete'])
        result['state'] = (
            'pending'
            if not row['frozen']
            else 'loading'
            if counts.get('pending', 0) or counts.get('retrying', 0) or not row['scan_complete']
            else 'done'
        )
        if row['frozen'] and not result['scan_complete']:
            result['state'] = 'selecting'
        if row['paused'] and result['state'] != 'done':
            result['state'] = 'paused'
        elif result.get('waiting') and result['state'] != 'done':
            result['state'] = 'waiting'
        if result.get('cancelled'):
            result['state'] = 'cancelled'
        return result
