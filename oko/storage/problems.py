"""Current reader obstacles, computed from Jobs, source waits and settings.

Nothing here is stored: `jobs.problem_since`, saved together with the reason, is
the only persisted fact. Command receipts are the separate journal of user actions.
"""

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from oko.domain.job import TELEGRAM_ONLY
from oko.storage import problem_links
from oko.storage.database import Row, expect_row
from oko.storage.job_writes import IS_PROBLEM
from oko.storage.reader_status import changed as status_changed
from oko.storage.reading import reading_snapshot
from oko.storage.youtube import readable_timestamp

if TYPE_CHECKING:
    from oko.storage.store import Store

# These waits are explained by a setting or by the shared YouTube pause.
_EXPLAINED = ('codex-choice', 'ai-permission', 'youtube-admission')
_TITLES = {
    'discover': 'Не удалось обновить источник',
    'fetch': 'Не удалось загрузить материал',
    'download_media': 'Не удалось загрузить вложение',
}


def _problem(code: str, operation: str, scope: str, **values: Any) -> dict[str, Any]:
    """The identity is the cause itself, so it stays the same between requests."""
    identity = hashlib.sha256('\0'.join((code, operation, scope)).encode()).hexdigest()[:32]
    defaults: dict[str, Any] = dict(
        consequence='Сохранённое содержимое остаётся доступным.',
        objects=[],
        created_at=None,
        state='current',
        next_at=None,
    )
    return defaults | values | dict(id=identity, code=code, operation='producer:' + operation)


def _action_context(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get('title'), str):
        return None
    action = value.get('action')
    if 'action' not in value or (
        action is not None and (not isinstance(action, dict) or not isinstance(action.get('kind'), str))
    ):
        return None
    objects = value.get('objects')
    if not isinstance(objects, list) or any(
        not isinstance(obj, dict)
        or obj.get('kind') not in ('settings', 'feed', 'folder', 'material')
        or not isinstance(obj.get('id'), str)
        or not obj['id']
        or set(obj) - {'kind', 'id', 'label'}
        for obj in objects
    ):
        return None
    attempt = value.get('request_attempt')
    if attempt is not None and not isinstance(attempt, str):
        return None
    error = value.get('command_error')
    if error is not None:
        if not isinstance(error, str):
            return None
        try:
            if not isinstance(json.loads(error), dict):
                return None
        except (TypeError, ValueError):
            return None
    return value


def _action_receipt_context(raw: str, identity: str) -> dict[str, Any] | None:
    context = _action_context(raw)
    if context is None:
        return None
    if 'command_context' not in context:
        return context
    saved = context['command_context']
    if not isinstance(saved, dict):
        return None
    try:
        expected = json.loads(identity)
    except (TypeError, ValueError):
        return None
    if not isinstance(expected, dict):
        return None

    def canonical(value: dict[str, Any]) -> dict[str, Any]:
        result = dict(value)
        field = (
            'keys'
            if result.get('operation') == 'settings_patch'
            else 'fields'
            if result.get('operation') == 'feed_patch'
            else None
        )
        if field and isinstance(result.get(field), list) and all(isinstance(item, str) for item in result[field]):
            result[field] = sorted(result[field])
        return result

    return context if canonical(expected) == canonical(saved) else None


@dataclass(frozen=True)
class CommandRecord:
    identity: str
    context_json: str | None
    error_json: str | None
    result: str
    updated: float


class CommandContextMismatch(ValueError):
    pass


class Problems:
    def __init__(self, store: 'Store') -> None:
        self.store, self.db = store, store.db
        self._receipt_cleanup_cursor: tuple[float, int] | None = None
        with self.db:
            # No command survives a restart, so its outcome is unknown.
            if self.db.execute("UPDATE reader_action_results SET result='unknown' WHERE result='pending'").rowcount:
                status_changed(self.db)

    @reading_snapshot()
    def current(self, now: float) -> list[dict[str, Any]]:
        youtube = self.store.youtube.status(now)
        jobs = self._job_rows()
        result = [
            *self._history(),
            *self._codex_choice(),
            *self._jobs(jobs, youtube, now),
            *self._incomplete({row['affected'] for row in jobs}, youtube),
            *self._youtube_pause(youtube),
            *self._actions(),
        ]
        result.sort(key=lambda problem: (-(problem['created_at'] or 0.0), problem['id']))
        return result

    def _job_rows(self) -> list[Row]:
        return list(
            self.db.execute(
                f"""SELECT jobs.kind,jobs.status,jobs.reason_code,jobs.reason_message,jobs.problem_since,m.resource_key,
                CASE WHEN jobs.kind='discover' THEN jobs.item ELSE coalesce(own.feed_id,root.feed_id,jobs.feed_id,'') END AS feed,
                CASE WHEN jobs.kind='discover' THEN NULL ELSE coalesce(root.id,own.id) END AS affected
                FROM jobs
                LEFT JOIN media_files m ON jobs.kind='download_media' AND m.id=jobs.item
                LEFT JOIN publications own ON own.id=CASE WHEN jobs.kind='download_media' THEN m.publication_id ELSE jobs.item END
                LEFT JOIN publication_links link ON link.target_publication_id=own.id
                LEFT JOIN publications root ON root.id=link.source_publication_id
                WHERE {IS_PROBLEM} AND (jobs.kind='discover' OR own.id IS NOT NULL)
                ORDER BY jobs.problem_since DESC NULLS LAST,jobs.id DESC,root.id"""
            ).fetchall()
        )

    def _jobs(self, rows: list[Row], youtube: dict[str, Any], now: float) -> list[dict[str, Any]]:
        feeds = {row['feed'] for row in rows if row['reason_code'] is None}
        videos = (
            {
                row['id']
                for row in self.db.execute("SELECT id FROM feeds WHERE kind='youtube' AND id=ANY(%s)", (sorted(feeds),))
            }
            if feeds
            else set()
        )
        groups: dict[tuple[str, str, str], list[Row]] = {}
        for row in rows:
            code, kind = row['reason_code'], row['kind']
            if code in _EXPLAINED or code == TELEGRAM_ONLY:
                continue
            captions = row['resource_key'] == 'youtube:subtitles'
            if captions and youtube['paused']:
                continue
            # A coded reason is a failure; without a code this is the ordinary turn in the YouTube queue.
            queued = captions or kind == 'fetch' and row['feed'] in videos
            if queued and code is None and row['status'] in ('pending', 'running') and youtube['next_at'] > now:
                continue
            code = code or 'work-' + kind
            # One missing model stops every feed: the reader fixes it once.
            key = (code, 'processor-config', '') if code == 'processor-config' else (code, kind, row['feed'])
            groups.setdefault(key, []).append(row)
        return [self._job_group(code, kind, feed, members) for (code, kind, feed), members in groups.items()]

    @staticmethod
    def _job_group(code: str, kind: str, feed: str, rows: list[Row]) -> dict[str, Any]:
        latest = rows[0]
        status = latest['status']
        next_step = (
            'Включите обработку, чтобы повторить попытку.'
            if status == 'blocked'
            else 'Повторите загрузку вручную.'
            if status in ('done', 'failed')
            else 'Проверьте доступность источника.'
            if status == 'unavailable'
            else 'Откройте настройки обработчика.'
            if code == 'processor-config'
            else 'Око повторит попытку автоматически.'
        )
        if code == 'source-reconnect':
            next_step = 'Проверьте привязку источника; доступ не изменяется автоматически.'
        values: dict[str, Any] = dict(
            title='Требуется настройка обработчика'
            if code == 'processor-config'
            else _TITLES.get(kind, 'Не удалось обработать материал'),
            next_step=next_step,
            objects=[
                dict(kind=object_kind, id=identity)
                for object_kind, identity in dict.fromkeys(
                    ('feed', row['feed']) if row['kind'] == 'discover' else ('material', row['affected'])
                    for row in rows
                )
            ],
            created_at=min((row['problem_since'] for row in rows if row['problem_since'] is not None), default=None),
            state='retrying'
            if all(
                row['status'] == 'running' or row['status'] in ('pending', 'blocked') and not row['reason_message']
                for row in rows
            )
            else 'current',
        )
        if reason := next((row['reason_message'] for row in rows if row['reason_message']), None):
            values['reason'] = reason
        return _problem(code, kind, feed, **values)

    def _incomplete(self, explained: set[str | None], youtube: dict[str, Any]) -> list[dict[str, Any]]:
        """Materials that stay incomplete although no Job is working on or failing for them."""
        rows = self.db.execute(
            """WITH candidate AS (
                SELECT id FROM publications WHERE status='pending_collection'
                UNION SELECT m.publication_id FROM media_files m
                    LEFT JOIN jobs j ON j.kind='download_media' AND j.item=m.id
                    WHERE m.status<>'ready' AND (m.status<>'pending_download' OR j.id IS NOT NULL)
                      AND (m.status<>'unavailable' OR j.status IS DISTINCT FROM 'done' OR j.reason_code IS DISTINCT FROM 'subtitles_absent'))
            SELECT p.id,p.feed_id,f.kind FROM candidate JOIN publications p ON p.id=candidate.id
            JOIN feeds f ON f.id=p.feed_id
            WHERE p.content ? 'blocks' AND NOT EXISTS (
                SELECT 1 FROM (SELECT p.id UNION ALL SELECT target_publication_id FROM publication_links WHERE source_publication_id=p.id) part(id)
                WHERE EXISTS (SELECT 1 FROM jobs j WHERE j.kind IN ('fetch','rebuild') AND j.item=part.id AND j.status IN ('pending','running'))
                   OR EXISTS (SELECT 1 FROM media_files m JOIN jobs j ON j.kind='download_media' AND j.item=m.id
                       WHERE m.publication_id=part.id AND j.status IN ('pending','running')))
            ORDER BY p.id"""
        ).fetchall()
        groups: dict[str, list[str]] = {}
        for row in rows:
            if row['id'] not in explained and not (youtube['paused'] and row['kind'] == 'youtube'):
                groups.setdefault(row['feed_id'], []).append(row['id'])
        return [
            _problem(
                'material-incomplete',
                'incomplete',
                feed,
                title='Материал сохранён не полностью',
                consequence='Доступная часть остаётся пригодной для чтения.',
                next_step='Повторите загрузку или откройте доступную часть.',
                objects=[dict(kind='material', id=item) for item in items],
            )
            for feed, items in groups.items()
        ]

    def _youtube_pause(self, youtube: dict[str, Any]) -> list[dict[str, Any]]:
        if not youtube['paused']:
            return []
        waiting = [
            row['affected']
            for row in self.db.execute(
                """SELECT DISTINCT coalesce(root.id,own.id) AS affected FROM jobs j
                LEFT JOIN media_files m ON j.kind='download_media' AND m.id=j.item
                JOIN publications own ON own.id=CASE WHEN j.kind='download_media' THEN m.publication_id ELSE j.item END
                LEFT JOIN publication_links link ON link.target_publication_id=own.id
                LEFT JOIN publications root ON root.id=link.source_publication_id
                JOIN feeds f ON f.id=coalesce(own.feed_id,root.feed_id)
                WHERE j.status IN ('pending','running') AND f.kind='youtube'
                  AND (j.kind='fetch' OR m.resource_key='youtube:subtitles') ORDER BY 1"""
            )
        ]
        known = readable_timestamp(youtube['next_at'])
        return [
            _problem(
                'youtube-admission',
                'youtube-admission',
                '',
                title='YouTube ограничил запросы',
                consequence=f'Ожидают субтитров: {len(waiting)}.'
                + ('' if known else ' Время следующей попытки недоступно.'),
                next_step='Око повторит получение после паузы.',
                objects=[dict(kind='material', id=item) for item in waiting],
                state='retrying',
                created_at=self.store.youtube.blocked_since(),
                next_at=youtube['next_at'] if known else None,
            )
        ]

    def _codex_choice(self) -> list[dict[str, Any]]:
        if self.store.codex_config() is not None:
            return []
        subscriptions = self.store.subscriptions
        for configuration in (subscriptions.effective('oko', 'global'), *subscriptions.effective_feeds().values()):
            values = configuration['effective']
            if values['processor']['value'] == 'codex' and any(
                values[key]['value'] for key in ('theses', 'prompt_filters')
            ):
                return [
                    _problem(
                        'codex-choice',
                        'status',
                        '',
                        title='Не выбрана модель Codex',
                        consequence='Тезисы пока не создаются.',
                        next_step='Выберите и сохраните модель для каждого действия.',
                        objects=[dict(kind='settings', id='global')],
                    )
                ]
        return []

    def _history(self) -> list[dict[str, Any]]:
        return [
            _problem(
                'history-invalid',
                'status',
                feed['id'],
                title='Повреждена история фида',
                consequence='Новые публикации этого фида не собираются; сохранённые данные остаются доступными.',
                next_step='Проверьте сохранённую историю фида.',
                objects=[dict(kind='feed', id=feed['id'])],
            )
            for feed in self.store.subscriptions.feeds_with_history()
            if feed.get('initial_history_invalid')
        ]

    def _actions(self) -> list[dict[str, Any]]:
        """The latest attempt of each command is a problem while it failed or its outcome is unknown."""
        rows = self.db.execute(
            """SELECT id,identity,body,started,result FROM reader_action_results r WHERE result IN ('failed','unknown')
            AND NOT EXISTS (SELECT 1 FROM reader_action_results newer WHERE newer.identity=r.identity AND newer.sequence>r.sequence)"""
        ).fetchall()
        result = []
        for receipt in rows:
            unknown = receipt['result'] == 'unknown'
            context = _action_receipt_context(receipt['body'], receipt['identity'])
            operation = 'legacy-action'
            if context and context.get('command_context'):
                error = json.loads(context['command_error']) if context.get('command_error') else None
                operation = json.dumps(dict(context=context['command_context'], error=error))
            result.append(
                dict(
                    id=receipt['id'],
                    code='action-unknown' if unknown else 'action-failed',
                    operation=operation,
                    title='Результат действия пока неизвестен' if unknown or not context else context['title'],
                    consequence='Око сверяет результат; действие не повторяется автоматически.'
                    if unknown
                    else 'Не удалось подтвердить выполнение действия.',
                    next_step='Проверьте состояние после восстановления связи.'
                    if unknown
                    else 'Вернитесь к действию, чтобы исправить проблему.',
                    objects=[dict(kind=obj['kind'], id=obj['id']) for obj in context['objects']] if context else [],
                    request_id=receipt['id'],
                    created_at=receipt['started'],
                    state='current',
                    next_at=None,
                )
            )
        return result

    def cleanup_receipts(self, cutoff: float) -> None:
        previous = self._receipt_cleanup_cursor
        current = problem_links.cleanup(self.db, cutoff, previous)
        if current != previous:
            if self.db.in_transaction:
                self.db.after_rollback(lambda: setattr(self, '_receipt_cleanup_cursor', previous))
            self._receipt_cleanup_cursor = current

    def command_record(self, identity: str) -> CommandRecord | None:
        row = self.db.execute(
            'SELECT identity,body,result,completed,started FROM reader_action_results WHERE id = %s', (identity,)
        ).fetchone()
        if row is None:
            return None
        body = _action_receipt_context(row['body'], row['identity'])
        return CommandRecord(
            row['identity'],
            json.dumps(body['command_context']) if body and 'command_context' in body else None,
            body.get('command_error') if body else None,
            row['result'],
            row['completed'] or row['started'],
        )

    def command_error(self, identity: str, error_json: str) -> None:
        row = self.db.execute('SELECT identity,body FROM reader_action_results WHERE id = %s', (identity,)).fetchone()
        body = _action_receipt_context(row['body'], row['identity']) if row else None
        if body is None:
            return
        body['command_error'] = error_json
        with self.db:
            self.db.execute('UPDATE reader_action_results SET body = %s WHERE id = %s', (json.dumps(body), identity))
            status_changed(self.db)

    def action_started(
        self,
        identity: str,
        context: dict[str, Any],
        now: float,
        *,
        restart: bool = False,
        expected_identity: str | None = None,
    ) -> None:
        if restart:
            context = dict(context, request_attempt=uuid.uuid4().hex)
        with self.db:
            prior = self.db.execute('SELECT identity FROM reader_action_results WHERE id = %s', (identity,)).fetchone()
            if restart and prior and prior['identity'] != (expected_identity or context['identity']):
                raise CommandContextMismatch('Контекст команды не совпадает')
            self.db.execute(
                'INSERT INTO reader_action_results ( id , identity , body , started , result ) VALUES ( %s , %s , %s , %s , %s ) ON CONFLICT DO NOTHING',
                (identity, context['identity'], json.dumps(context), now, 'pending'),
            )
            if restart:
                self.db.execute(
                    "UPDATE reader_action_results SET body = %s , started = %s , completed = NULL , result = 'pending' WHERE id = %s",
                    (json.dumps(context), now, identity),
                )
            status_changed(self.db)

    def action_finished(self, identity: str, succeeded: bool, now: float) -> None:
        with self.db:
            if self.db.execute(
                "UPDATE reader_action_results SET completed = %s , result = %s WHERE id = %s AND result != 'abandoned'",
                (now, 'succeeded' if succeeded else 'failed', identity),
            ).rowcount:
                status_changed(self.db)

    def report_action(self, identity: str, context: dict[str, Any], result: str, now: float) -> str:
        existed = self.command_record(identity)
        self.action_started(identity, context, now)
        row = expect_row(
            self.db.execute(
                'SELECT identity,body,result,completed,started FROM reader_action_results WHERE id = %s', (identity,)
            ).fetchone()
        )
        if row['identity'] != context['identity']:
            raise CommandContextMismatch('Контекст действия не совпадает')
        if existed and existed.result == 'pending' and existed.context_json:
            return 'pending'
        if row['result'] in ('pending', 'unknown'):
            with self.db:
                self.db.execute('UPDATE reader_action_results SET result = %s WHERE id = %s', (result, identity))
                status_changed(self.db)
            return result
        return str(row['result'])

    def abandon(self, identity: str, validate_context: Callable[[Any, str, Any], bool] | None = None) -> bool:
        if '\x00' in identity:
            return False
        receipt = self.db.execute(
            'SELECT identity,body,result,completed,started FROM reader_action_results WHERE id = %s', (identity,)
        ).fetchone()
        context = _action_context(receipt['body']) if receipt else None
        if not receipt or receipt['result'] != 'failed' or context is None or context.get('discardable') is not True:
            return False
        if validate_context is not None and not validate_context(
            context.get('command_context'), receipt['identity'], context.get('command_error')
        ):
            return False
        with self.db:
            self.db.execute("UPDATE reader_action_results SET result = 'abandoned' WHERE id = %s", (identity,))
            status_changed(self.db)
        return True
