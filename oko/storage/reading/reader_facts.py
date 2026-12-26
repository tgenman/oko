"""Batched reader facts over the existing PostgreSQL/file storage."""

import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from oko.diagnostics import redact
from oko.domain.job import TELEGRAM_ONLY
from oko.domain.reader import WorkSummary
from oko.storage.database import Connection, Row, expect_row
from oko.storage.feeds.collection_status import timestamp
from oko.storage.feeds.subscriptions import SubscriptionRepository
from oko.storage.library import material_read
from oko.storage.library.media import MediaFiles
from oko.storage.processing.processing_input import ProcessingInputs
from oko.storage.reading.card_read import card
from oko.storage.reading.unified_publication import project
from oko.storage.snapshot import reader_now, retry_time
from oko.storage.work.job_writes import IS_PROBLEM


@dataclass(eq=False)
class ReaderFacts:
    db: Connection
    media: MediaFiles
    subscriptions: SubscriptionRepository
    processing_inputs: ProcessingInputs
    clock: Callable[[], float]
    wall_clock: Callable[[], float]

    def card(self, identity: str) -> dict[str, Any] | None:
        return card(self.media, identity)

    def unified_publication(self, identity: str) -> dict[str, Any]:
        value = project(self.db, self.media.root, identity, self.clock(), self.wall_clock())
        row = material_read.item(self.db, identity)
        if row and row['feed_id'] is not None:
            self.processing_inputs.mark_stale(identity, row['feed_id'], value['processing_metadata'])
            if not row['viewed']:
                present = {job['operation'] for job in value['jobs'] if job['object_id'] == identity}
                for kind in ('filter', 'theses'):
                    if (
                        kind not in present
                        and not self.processing_inputs.stage_enabled(identity, kind)
                        and self.processing_inputs.input_hash(identity, kind) is not None
                    ):
                        value['jobs'].append(
                            dict(
                                operation=kind,
                                object_id=identity,
                                status='blocked',
                                reason_code=None,
                                reason_message=None,
                                retry_at=None,
                            )
                        )
        files = {item['id']: item for item in value['media']}
        for owner in [{'id': identity, 'content': value['content']}, *value['linked_publications']]:
            for block in owner['content'].get('blocks', []):
                file = (
                    files.get(block.get('media_id'))
                    if block.get('type') == 'media' and block.get('role') == 'subtitles'
                    else None
                )
                if file and file['status'] == 'ready' and file['url'] is None:
                    self.media.repair(owner['id'])
        return value

    def item(self, identity: str) -> dict[str, Any] | None:
        row = material_read.item(self.db, identity)
        return dict(row) if row else None

    def inputs(self, identities: set[str], *, cards_only: bool = False) -> AbstractContextManager[None]:
        return material_read.material_inputs(self.db, identities, cards_only=cards_only)

    def card_validators(self, identities: list[str]) -> dict[str, tuple[Any, ...]]:
        if not identities:
            return {}
        now = reader_now(self.clock())
        rows = self.db.execute(
            """SELECT i.id,i.xmin::text AS row_generation,i.feed_id,f.kind,f.transport,
            j.status AS fetch_status,CASE WHEN j.status='pending' AND j.next>%s THEN j.next END AS fetch_deadline,
            media.loading AS media_loading,media.deadline AS media_deadline,linked.children
            FROM publications i
            LEFT JOIN feeds f ON f.id=i.feed_id
            LEFT JOIN jobs j ON j.kind='fetch' AND j.item=i.id
            LEFT JOIN LATERAL (SELECT coalesce(bool_or(mj.status='running' OR (mj.status='pending' AND mj.next<=%s)),false) AS loading,
                min(mj.next) FILTER (WHERE mj.status='pending' AND mj.next>%s) AS deadline
                FROM media_files m JOIN jobs mj ON mj.item=m.id AND mj.kind='download_media' WHERE m.publication_id=i.id) media ON true
            LEFT JOIN LATERAL (SELECT coalesce(jsonb_agg(jsonb_build_array(child.id,child.xmin::text) ORDER BY child.id),'[]'::jsonb) AS children
                FROM publication_links l JOIN publications child ON child.id=l.target_publication_id
                WHERE l.source_publication_id=i.id) linked ON true
            WHERE i.id=ANY(%s)""",
            (now, now, now, identities),
        )
        return {
            row['id']: (
                row['row_generation'],
                row['feed_id'],
                row['kind'],
                row['transport'],
                row['fetch_status'],
                row['fetch_deadline'],
                row['media_loading'],
                row['media_deadline'],
                row['children'],
            )
            for row in rows
        }

    def feed_resources(
        self, identities: set[str] | None = None
    ) -> dict[str, tuple[dict[str, Any], dict[str, Any] | None]]:
        subscriptions = self.subscriptions
        rows = subscriptions.feeds_with_history() if identities is None else subscriptions.feeds_many(identities)
        bindings = {}
        for start in range(0, len(rows), 400):
            bindings.update(subscriptions.telegram.bindings([row['id'] for row in rows[start : start + 400]]))
        return {row['id']: (row, bindings.get(row['id'])) for row in rows}

    def avatar(self, feed: str, revision: str) -> tuple[bytes, str] | None:
        row = self.db.execute(
            'SELECT avatar_image AS image, avatar_mime AS mime FROM feeds WHERE id = %s AND avatar_digest = %s AND NOT deleted',
            (feed, revision),
        ).fetchone()
        return (bytes(row['image']), row['mime']) if row else None

    def material_feeds(self, identities: set[str]) -> dict[str, str]:
        return (
            {
                row['id']: row['feed_id']
                for row in self.db.execute(
                    f'SELECT i.id , i.feed_id AS feed_id FROM publications i WHERE i.id IN ( {",".join("%s" for _ in identities)} )',
                    tuple(identities),
                )
            }
            if identities
            else {}
        )

    def hidden_problem_objects(self, materials: set[str], feeds: set[str]) -> tuple[set[str], set[str]]:
        db = self.db
        hidden_materials = (
            {
                row['id']
                for row in db.execute(
                    'SELECT p.id FROM publications p JOIN feeds f ON f.id=p.feed_id WHERE f.deleted AND p.id=ANY(%s)',
                    (sorted(materials),),
                )
            }
            if materials
            else set()
        )
        hidden_feeds = (
            {row['id'] for row in db.execute('SELECT id FROM feeds WHERE deleted AND id=ANY(%s)', (sorted(feeds),))}
            if feeds
            else set()
        )
        return hidden_materials, hidden_feeds

    def missing_material(self, identity: str) -> bool:
        return self.db.execute('SELECT 1 FROM publications WHERE id = %s', (identity,)).fetchone() is None

    def ready_sources(self, feeds: list[str]) -> int:
        if not feeds:
            return 0
        return int(
            expect_row(
                self.db.execute(
                    """SELECT count(*) FROM unnest(%s::text[]) f(id)
            WHERE NOT EXISTS (SELECT 1 FROM jobs j
                WHERE j.item=f.id
                    AND j.status IN ('pending','running') AND j.kind='discover' OFFSET 0)
            AND NOT EXISTS (SELECT 1 FROM publications owner WHERE owner.feed_id=f.id AND EXISTS (
                SELECT 1 FROM jobs j WHERE j.item=owner.id AND j.status IN ('pending','running')
                    AND j.kind IN ('fetch','filter','theses') OFFSET 0) OFFSET 0)""",
                    (feeds,),
                ).fetchone()
            )[0]
        )

    def work_summary(self, *, include_problems: bool = False) -> list[WorkSummary]:
        condition = "jobs.status IN ('pending','running')"
        if include_problems:
            # Match each existing partial index separately; a combined OR scans
            # the completed archive even when it has no problems.
            condition = f"""jobs.id IN (SELECT id FROM jobs WHERE status IN ('pending','running')
                UNION SELECT id FROM jobs WHERE {IS_PROBLEM} AND status<>'done')"""
        now, wall = self.clock(), self.wall_clock()
        rows = self.db.execute(
            f"SELECT jobs . kind , jobs . status , jobs . reason_code AS reason_code , (jobs.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at > %s) AS source_wait , count ( * ) AS count , coalesce(bool_or(jobs.problem_since > %s),false) AS recent_problem , CASE WHEN jobs . kind = 'discover' THEN NULLIF ( jobs . item , '' ) WHEN jobs . kind = 'download_media' THEN ( SELECT i.feed_id FROM media_files m JOIN publications i ON i . id = m . publication_id WHERE m . id = jobs . item ) ELSE items.feed_id END AS feed , min ( jobs . next ) AS next , sum ( CASE WHEN jobs . status IN ('failed','unavailable') OR jobs . reason_message IS NOT NULL OR jobs . reason_code IS NOT NULL THEN 1 ELSE 0 END ) AS errors FROM jobs LEFT JOIN publications items ON items . id = jobs . item WHERE {condition} GROUP BY jobs . kind , jobs . status , jobs . reason_code , source_wait , feed ORDER BY min ( jobs . id )",
            (wall, wall - 86400),
        ).fetchall()
        feed_ids = sorted({row['feed'] for row in rows if row['feed']})
        deleted = (
            {row['id'] for row in self.db.execute('SELECT id FROM feeds WHERE deleted AND id=ANY(%s)', (feed_ids,))}
            if feed_ids
            else set()
        )
        return [
            WorkSummary(
                row['kind'],
                row['status'],
                row['feed'],
                row['count'],
                row['reason_code']
                or ('source-wait' if row['source_wait'] else row['kind'] + '-failed' if row['errors'] else None),
                retry_time(row['next'], now, wall)
                if row['status'] == 'pending' and (row['errors'] or row['source_wait']) and row['next']
                else None,
                row['recent_problem'],
            )
            for row in rows
            if row['feed'] not in deleted
        ]

    def source_statuses(self) -> list[dict[str, Any]]:
        return [
            dict(feed_id=row['key'].split(':', 1)[1], **json.loads(row['value']))
            for row in self.db.execute('SELECT * FROM state WHERE key LIKE %s', ('feed-status:%',))
        ]

    def _snapshot_inputs(self, feeds: list[str], details: bool) -> tuple[list[Row], dict[str, dict[str, Any]]]:
        """Select only the requested feeds; summary never transfers diagnostic bodies."""
        jobs: list[Row] = []
        results: dict[str, dict[str, Any]] = {}
        attempt_fields = (
            'j.collection_attempt AS attempt_data'
            if details
            else "j.collection_attempt->>'attempt_id' AS saved_attempt, j.collection_attempt->>'started_at' AS started_at, j.collection_attempt->>'finished_at' AS finished_at, j.collection_attempt->>'elapsed_seconds' AS elapsed_seconds, j.collection_attempt #>> '{last_error,resolved}' AS error_resolved"
        )
        result_fields = (
            'f.last_collection_result AS result_data'
            if details
            else "f.last_collection_result->>'success_at' AS success_at, f.last_collection_result->>'duration' AS duration, f.last_collection_result #>> '{last_error,resolved}' AS error_resolved"
        )
        fields = 'j.id,j.kind,j.item,j.status,j.generation,j.next,j.reason_message,j.queued_wall,j.reason_code,j.collection_attempt'
        outer_fields = (
            'j.id,j.kind,j.item,j.status,j.generation,j.next,j.reason_message,j.queued_wall,j.reason_code,j.feed'
        )
        for start in range(0, len(feeds), 400):
            batch = feeds[start : start + 400]
            marks = ','.join('%s' for _ in batch)
            discoveries = batch
            discovery_marks = ','.join('%s' for _ in discoveries)
            # Job kinds are disjoint, so these branches cannot duplicate an operation.
            selected = f"SELECT {fields} , j . item AS feed FROM jobs j WHERE j . kind = 'discover' AND j . item IN ( {discovery_marks} ) UNION ALL SELECT {fields} , i.feed_id AS feed FROM jobs j JOIN publications i ON i . id = j . item WHERE j . kind = 'fetch' AND i.feed_id IN ( {marks} ) UNION ALL SELECT {fields} , i.feed_id AS feed FROM jobs j JOIN media_files m ON m . id = j . item JOIN publications i ON i . id = m . publication_id WHERE j . kind = 'download_media' AND i.feed_id IN ( {marks} )"
            jobs.extend(
                self.db.execute(
                    f"SELECT {outer_fields}, {attempt_fields} FROM ( {selected} ) j WHERE ( j . status IN ( 'pending' , 'running' , 'failed' , 'unavailable' ) OR j . status = 'done' AND j . reason_message IS NOT NULL AND NOT (j.kind='download_media' AND j.reason_code IS NOT DISTINCT FROM 'subtitles_absent') ) AND coalesce ( j . reason_code , '' ) != 'source-deleted' AND NOT ( j . status = 'unavailable' AND j . reason_code IS NOT DISTINCT FROM %s )",
                    (discoveries + batch + batch + [TELEGRAM_ONLY]),
                ).fetchall()
            )
            # Results saved before such posts stopped being errors still carry one.
            expected = "EXISTS(SELECT 1 FROM jobs e WHERE e.kind='fetch' AND e.item=substr(f.last_collection_result #>> '{last_error,operation_id}',7) AND e.status='unavailable' AND e.reason_code=%s) AS telegram_only"
            for row in self.db.execute(
                f'SELECT f.id, f.last_discovery_at AS updated, {expected}, {result_fields} FROM feeds f WHERE f.id IN ( {marks} )',
                [TELEGRAM_ONLY] + batch,
            ):
                if details:
                    result = dict(row['result_data']) if row['result_data'] else {}
                else:
                    result = dict(
                        success_at=float(row['success_at']) if row['success_at'] is not None else None,
                        duration=float(row['duration']) if row['duration'] is not None else None,
                        last_error=dict(resolved=row['error_resolved'] == 'true')
                        if row['error_resolved'] is not None
                        else None,
                    )
                if row['telegram_only']:
                    result['last_error'] = None
                if not result.get('success_at') and row['updated'] is not None:
                    result['success_at'] = row['updated']
                results[row['id']] = result
        return jobs, results

    def collection_snapshot(
        self,
        feeds: list[dict[str, Any]],
        allowed: bool,
        reason: str,
        active: dict[int, dict[str, Any]],
        *,
        details: bool = False,
    ) -> list[dict[str, Any]]:
        now, wall = self.clock(), self.wall_clock()
        jobs, results = self._snapshot_inputs([feed['id'] for feed in feeds], details)
        groups: dict[str, list[dict[str, Any]]] = {}
        for job in jobs:
            if details:
                data = dict(job['attempt_data']) if job['attempt_data'] else {}
            else:
                data = dict(
                    attempt_id=job['saved_attempt'],
                    started_at=float(job['started_at']) if job['started_at'] is not None else None,
                    finished_at=float(job['finished_at']) if job['finished_at'] is not None else None,
                    elapsed_seconds=float(job['elapsed_seconds']) if job['elapsed_seconds'] is not None else None,
                    last_error=dict(resolved=job['error_resolved'] == 'true')
                    if job['error_resolved'] is not None
                    else None,
                )
            running = active.get(job['id'])
            if job['status'] == 'done' and not job['reason_message']:
                continue
            collecting = bool(running and running['generation'] == job['generation'] and allowed)
            wait = job['status'] == 'pending' and (job['next'] > now or bool(job['reason_message']))
            state = (
                'collecting'
                if collecting
                else 'waiting'
                if wait
                else 'error'
                if job['status'] in ('done', 'failed', 'unavailable') and job['reason_message']
                else 'queued'
            )
            if not allowed and state != 'error':
                state = 'paused'
            stage = (running['stage'] if running else '') or (
                'Finding publications'
                if job['kind'] == 'discover'
                else 'Downloading attachment'
                if job['kind'] == 'download_media'
                else 'Downloading content'
            )
            elapsed = (
                running['elapsed_seconds']
                if collecting and running
                else data.get('elapsed_seconds')
                if state in ('paused', 'error')
                else max(0.0, wall - data['finished_at'])
                if state == 'waiting' and data.get('finished_at')
                else max(0.0, wall - job['queued_wall'])
                if state == 'queued' and job['queued_wall'] is not None
                else None
            )
            groups.setdefault(job['feed'], []).append(
                dict(
                    operation_id=f'{job["kind"]}:{job["item"]}',
                    attempt_id=data.get('attempt_id'),
                    kind='fetch' if job['kind'] == 'download_media' else job['kind'],
                    state=state,
                    stage=stage,
                    reason=redact(reason if state == 'paused' else job['reason_message'] or ''),
                    elapsed_seconds=elapsed,
                    time_kind='attempt'
                    if state in ('collecting', 'paused', 'error')
                    else 'waiting'
                    if state == 'waiting'
                    else 'queue',
                    queued_at=timestamp(job['queued_wall']),
                    started_at=timestamp(data.get('started_at')),
                    finished_at=timestamp(data.get('finished_at')),
                    retry_at=timestamp(wall + max(0.0, job['next'] - now)) if wait else None,
                    last_error=data.get('last_error'),
                )
            )
        sources = []
        ranks = {
            'collecting': 0,
            'error': 1,
            'waiting': 2,
            'queued': 3,
            'paused': 4,
            'unavailable': 5,
            'complete': 6,
            'never': 7,
        }
        for feed in feeds:
            operations = groups.get(feed['id'], [])
            operations.sort(
                key=lambda op: (
                    ranks[op['state']],
                    -(op['elapsed_seconds'] or 0) if op['state'] == 'collecting' else op['retry_at'] or '',
                    op['operation_id'],
                )
            )
            result = results.get(feed['id'], {})
            primary = operations[0] if operations else None
            state = primary['state'] if primary else 'complete' if result.get('success_at') else 'never'
            if feed['connection'] != 'connected':
                state = 'unavailable'
            sources.append(
                dict(
                    feed_id=feed['id'],
                    title=feed['title'],
                    source_url=redact(next(iter(feed.get('original_urls') or []), '') or feed.get('url') or ''),
                    source_kind=feed['kind'],
                    access=feed.get('collection_access', feed.get('transport', feed['kind'])),
                    state=state,
                    operation=primary,
                    operation_count=len(operations),
                    error_count=sum(
                        op['state'] == 'error' or bool(op['last_error'] and not op['last_error']['resolved'])
                        for op in operations
                    ),
                    waiting_count=sum(op['state'] == 'waiting' for op in operations),
                    last_success_at=timestamp(result.get('success_at')),
                    last_success_seconds=result.get('duration'),
                    has_details=bool(operations or result.get('last_error')),
                    history=feed.get('initial_history'),
                    operations=operations,
                    last_error=result.get('last_error'),
                )
            )
        sources.sort(
            key=lambda s: (
                ranks[s['state']],
                -(s['operation']['elapsed_seconds'] or 0) if s['state'] == 'collecting' else 0,
                s['operation']['retry_at'] or '9999' if s['state'] == 'waiting' and s['operation'] else '',
                s['title'].casefold(),
            )
        )
        return sources
