"""Current reader obstacles, computed from Jobs, source waits and settings.

Nothing here is stored: `jobs.problem_since`, saved together with the reason, is
the only persisted fact.
"""

import hashlib
from dataclasses import dataclass
from typing import Any

from oko.domain.job import TELEGRAM_ONLY
from oko.storage.database import Connection, Row
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.snapshot import reading_snapshot
from oko.storage.work.job_writes import IS_PROBLEM
from oko.storage.work.youtube import YouTubeAccess, readable_timestamp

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


@dataclass(eq=False)
class Problems:
    db: Connection
    subscriptions: SubscriptionRepository
    youtube: YouTubeAccess

    @reading_snapshot()
    def current(self, now: float) -> list[dict[str, Any]]:
        youtube = self.youtube.status(now)
        jobs = self._job_rows()
        result = [
            *self._codex_choice(),
            *self._jobs(jobs, youtube, now),
            *self._incomplete({row['affected'] for row in jobs}, youtube),
            *self._youtube_pause(youtube),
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
                created_at=self.youtube.blocked_since(),
                next_at=youtube['next_at'] if known else None,
            )
        ]

    def _codex_choice(self) -> list[dict[str, Any]]:
        if self.subscriptions.codex_config() is not None:
            return []
        subscriptions = self.subscriptions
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
