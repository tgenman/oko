"""Attempt identity, conditional transitions and saved execution parameters."""

from oko.storage.reading import saved_content
from oko.storage.job_writes import execute as job_write, problem_since
from oko.storage.database import Row
import json
from oko.domain.collection import CollectionEffects
from oko.storage.collection_diagnostics import CollectionDiagnostics
from typing import Any, Literal
from dataclasses import dataclass
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from oko.storage.transaction import transaction
from typing import TYPE_CHECKING
from oko.storage import collection_jobs, material_read, processing_input, memberships
from oko.collection.adapters import AdapterIssue, AdapterErrorKind
from oko.storage import youtube_media

if TYPE_CHECKING:
    from oko.storage.store import Store

from oko.domain.job import Job

from oko.domain.processing import Kind, ProcessingInput

# The last three replace the saved input and name the status of its new attempt.
Transition = Literal['revision', 'unblock', 'block', 'cancel', 'done', 'pending', 'blocked']

_COLLECTION_CAPTURES = object()
_COLLECTION_OUTCOMES = object()
_ACTIVE_COLLECTION = object()


class JobRejected(Exception):
    pass


@dataclass
class CollectionApplicationState:
    effects: CollectionEffects
    diagnostics: CollectionDiagnostics
    capture_state: dict[str, Any]


class JobRepository:
    def __init__(self, store: 'Store') -> None:
        self.store = store

    def begin_collection(self, job: Job) -> None:
        db = self.store.db
        try:
            context = db.transaction_context
            if not db.in_transaction or not db.transaction_depth or context is None:
                raise RuntimeError('Collection Job requires an owning transaction')
            if job.kind not in ('discover', 'fetch', 'rebuild') or not self.valid(job):
                raise JobRejected('Collection Job is not a current attempt')
            previous = context.resources.get(_ACTIVE_COLLECTION)
            outcomes: dict[Job, bool] = context.resources.setdefault(_COLLECTION_OUTCOMES, {})
            if previous and not outcomes.get(previous['job'], False):
                raise RuntimeError('Previous Collection Job was not completed')
            state: dict[str, Any] = {'job': job, 'captured': False, 'applied': False}
            context.resources[_ACTIVE_COLLECTION] = state
            self._expect_collection_outcome(job)

            def require_completion() -> None:
                if not state['captured']:
                    raise RuntimeError('Collection Job produced no capture')
                if not state['applied']:
                    raise RuntimeError('Collection effects were not applied')
                if not outcomes.get(job, False):
                    raise RuntimeError('Collection Job was not completed')

            context.before_commit(require_completion)
        except BaseException:
            if db.transaction_depth:
                db.transaction_failed = True
            raise

    def register_collection_capture(
        self, captured: CollectionDiagnostics, *, operation: str, target: str
    ) -> CollectionEffects:
        context = self.store.db.transaction_context
        if not self.store.db.in_transaction or not self.store.db.transaction_depth or context is None:
            raise RuntimeError('Collection capture requires an owning transaction')
        state: dict[str, Any] | None = context.resources.get(_ACTIVE_COLLECTION)
        if state is None:
            raise JobRejected('Collection Job does not own this result')
        job: Job = state['job']
        if state['captured'] or (job.kind, job.item) != (operation, target) or not self.valid(job):
            raise JobRejected('Collection Job does not own this result')
        effects = captured.domain_effects()
        captures: dict[int, tuple[CollectionEffects, CollectionDiagnostics, Job, dict[str, Any]]] = (
            context.resources.setdefault(_COLLECTION_CAPTURES, {})
        )
        key = id(effects)
        captures[key] = (effects, captured, job, state)
        state['captured'] = True
        return effects

    def _expect_collection_outcome(self, job: Job) -> None:
        context = self.store.db.transaction_context
        if context is None:
            raise RuntimeError('Collection Job requires an owning transaction')
        outcomes: dict[Job, bool] = context.resources.setdefault(_COLLECTION_OUTCOMES, {})
        outcomes[job] = False

    def _complete_collection_outcome(self, job: Job) -> None:
        context = self.store.db.transaction_context
        if context is not None:
            outcomes: dict[Job, bool] = context.resources.get(_COLLECTION_OUTCOMES, {})
            if job in outcomes:
                outcomes[job] = True

    def after_commit(self, callback: Callable[[], None]) -> None:
        """Publish an attempt's in-memory completion only after its transaction commits."""
        self.store.db.after_commit(callback)

    def valid(self, job: Job) -> bool:
        row = self.store.db.execute(
            'SELECT status , generation , kind , item FROM jobs WHERE id = %s', (job.id,)
        ).fetchone()
        return bool(
            row
            and row['status'] == 'running'
            and row['generation'] == job.generation
            and row['kind'] == job.kind
            and row['item'] == job.item
        )

    def finish(self, job: Job, *, reason_code: str | None = None, reason_message: str | None = None) -> None:
        try:
            self._finish(job, reason_code=reason_code, reason_message=reason_message)
        except BaseException:
            if self.store.db.transaction_depth:
                self.store.db.transaction_failed = True
            raise

    def _finish(self, job: Job, *, reason_code: str | None, reason_message: str | None) -> None:
        if job.kind != 'discover':
            memberships.lock_graph(self.store.db)
        carries_reason = reason_message is not None and reason_code is not None and job.kind == 'fetch'
        changed = job_write(
            self.store.db,
            "UPDATE jobs SET status='done',reason_code=%s,reason_message=%s,problem_since="
            + (problem_since() if carries_reason else 'NULL')
            + ",manual_once=false,retry_at=NULL,retry_delay=0,wait_scope=NULL WHERE id=%s AND generation=%s AND status='running' AND kind=%s AND item=%s",
            (
                reason_code,
                reason_message,
                *((reason_code,) if carries_reason else ()),
                job.id,
                job.generation,
                job.kind,
                job.item,
            ),
        )
        if not changed.rowcount:
            raise JobRejected('Attempt no longer owns this job')
        if job.kind == 'filter':
            self.store.processing.filter_changed(job.item)
        self._complete_collection_outcome(job)

    def retired_media_jobs(self) -> list[tuple[Job, str | None]]:
        rows = self.store.db.execute("""SELECT j.id,j.item,j.generation,j.payload->>'retired_media_key' AS storage_key
            FROM jobs j WHERE j.kind='download_media' AND j.status<>'running' AND j.payload ? 'retired_media_key'
              AND NOT EXISTS (SELECT 1 FROM media_files m WHERE m.id=j.item)""").fetchall()
        return [(Job(row['id'], 'download_media', row['item'], row['generation']), row['storage_key']) for row in rows]

    def finish_retired_media_cleanup(self, job: Job, key: str | None) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Media cleanup requires an owning transaction')
        job_write(
            self.store.db,
            """DELETE FROM jobs j WHERE j.id=%s AND j.kind='download_media'
            AND j.item=%s AND j.generation=%s AND j.status<>'running' AND j.payload ? 'retired_media_key'
            AND j.payload->>'retired_media_key' IS NOT DISTINCT FROM %s
            AND NOT EXISTS (SELECT 1 FROM media_files m WHERE m.id=j.item)""",
            (job.id, job.item, job.generation, key),
        )

    def retarget_completed_media(self, job: Job, identity: str, publication: str) -> None:
        """Keep the accepted file and its completed Job together in one transaction."""
        if not self.store.db.in_transaction or not self.store.db.transaction_depth:
            raise RuntimeError('Media retarget requires an owning transaction')
        changed = job_write(
            self.store.db,
            """UPDATE jobs SET item=%s
            WHERE id=%s AND kind='download_media' AND item=%s AND status='done' AND generation=%s
              AND EXISTS (SELECT 1 FROM media_files WHERE id=%s AND publication_id=%s)
            """,
            (identity, job.id, job.item, job.generation, identity, publication),
        )
        if not changed.rowcount:
            self.store.db.transaction_failed = True
            raise JobRejected('Completed Job no longer owns its replacement media')

    def reconcile(
        self, kind: Kind, candidates: list[tuple[str, str | None, bool, str]], *, preserve_cancelled: bool = False
    ) -> None:
        memberships.lock_graph(self.store.db)
        db = self.store.db
        for item, input_hash, satisfied, revision in candidates:
            job = db.execute(
                "SELECT status,payload,input_snapshot->>'input_hash' AS input_hash FROM jobs WHERE kind=%s AND item=%s",
                (kind, item),
            ).fetchone()
            transition = self.transition(
                kind, item, job, input_hash, satisfied, revision, preserve_cancelled=preserve_cancelled
            )
            if transition is None:
                continue

            if transition == 'revision':
                job_write(
                    db,
                    "UPDATE jobs SET payload=jsonb_set(payload,'{input_revision}',to_jsonb(%s::text)) WHERE kind=%s AND item=%s",
                    (revision, kind, item),
                )
                continue
            if job and transition in ('unblock', 'block'):
                if transition == 'unblock':
                    job_write(
                        db,
                        """UPDATE jobs SET status='pending',
                        problem_since=CASE WHEN payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE problem_since END,
                        reason_code=CASE WHEN payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE reason_code END,
                        reason_message=CASE WHEN payload::jsonb->>'preclaim_blocked'='true' THEN NULL ELSE reason_message END,
                        payload=(payload-'preclaim_blocked')
                        WHERE kind=%s AND item=%s AND status='blocked'""",
                        (kind, item),
                    )
                    if kind == 'filter':
                        self.store.processing.filter_changed(item)
                    self.store.publications.status(item)
                else:
                    job_write(
                        db,
                        "UPDATE jobs SET status='blocked' WHERE kind=%s AND item=%s AND status='pending'",
                        (kind, item),
                    )
                    if kind == 'filter':
                        self.store.processing.filter_changed(item)
                    self.store.publications.status(item)
                continue
            if transition == 'cancel':
                job_write(
                    db,
                    "UPDATE jobs SET status='cancelled', generation=generation+1, reason_code=NULL, reason_message=NULL, problem_since=NULL, input_snapshot=NULL WHERE kind=%s AND item=%s",
                    (kind, item),
                )
                if kind == 'filter' and job:
                    self.store.processing.filter_changed(item)
            else:
                wall = self.store.wall_clock()
                job_write(
                    db,
                    "INSERT INTO jobs (kind,item,status,payload,input_snapshot) VALUES (%s,%s,%s,%s::jsonb,%s::jsonb) ON CONFLICT (kind,item) DO UPDATE SET status=excluded.status,payload=excluded.payload,input_snapshot=excluded.input_snapshot,generation=jobs.generation+1,next=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END,reason_code=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_code ELSE NULL END,problem_since=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.problem_since ELSE NULL END, reason_message=CASE WHEN excluded.status='pending' AND jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_message ELSE NULL END",
                    (
                        kind,
                        item,
                        transition,
                        json.dumps(dict(input_revision=revision)),
                        json.dumps(dict(input_hash=input_hash)),
                        wall,
                        wall,
                        wall,
                        wall,
                    ),
                )
                if kind == 'filter' and job:
                    self.store.processing.filter_changed(item)

    def transition(
        self,
        kind: Kind,
        item: str,
        job: Any,
        input_hash: str | None,
        satisfied: bool,
        revision: str,
        *,
        preserve_cancelled: bool = False,
    ) -> Transition | None:
        """Decide one stage Job change without writing; None means it is already current."""
        previous = job['input_hash'] if job else None
        if job and job['status'] == 'running' and job['payload'].get('input_revision') == revision:
            return None
        if job and job['status'] == 'done' and satisfied:
            return None
        if preserve_cancelled and job and job['status'] == 'cancelled' and (previous is None or previous == input_hash):
            return None
        if job and job['status'] == 'done' and previous is not None and previous == input_hash:
            return 'revision' if job['payload'].get('input_revision') != revision else None
        enabled = processing_input.stage_enabled(self.store, item, kind) if input_hash is not None else False
        if previous is not None and previous == input_hash and job['payload'].get('input_revision') == revision:
            # Reconsider blocked work only on an input/settings event. Running
            # attempts are allowed to finish when the switch is turned off.
            if job['status'] == 'blocked' and enabled:
                if job['payload'].get('preclaim_blocked') and not processing_input.can_start(
                    self.store, item, processing_input.processing_feed(self.store, item, kind)
                ):
                    return None
                return 'unblock'
            return 'block' if job['status'] == 'pending' and not enabled else None
        if input_hash is None:
            if previous is None and (job is None or job['status'] == 'cancelled'):
                return None
            if (
                kind == 'theses'
                and job
                and job['status'] == 'blocked'
                and processing_input.stage_enabled(self.store, item, 'theses')
            ):
                filtering = material_read.jobs(self.store.db, item).get('filter')
                if filtering and filtering['status'] in ('pending', 'running'):
                    return None
            return 'cancel'
        return 'done' if satisfied else 'pending' if enabled else 'blocked'

    def save_input(self, job: Job, work: ProcessingInput) -> None:
        selected = processing_input.settings(self.store, job.item)
        snapshot = dict(
            input_hash=work.input_hash,
            generation=job.generation,
            feed_id=selected['feed_id'],
            rules=selected['values'],
            public_ai=work.public_ai,
            public_processor=work.public_processor,
            no_input=work.no_input,
            sources=[dict(id=source.id, version=source.version) for source in work.request.sources],
        )
        changed = self.store.db.execute(
            "UPDATE jobs SET input_snapshot=%s::jsonb WHERE id=%s AND generation=%s AND status='running' AND input_snapshot->>'input_hash'=%s",
            (json.dumps(snapshot, ensure_ascii=False), job.id, job.generation, work.input_hash),
        ).rowcount
        if changed != 1:
            raise JobRejected('Attempt no longer owns this input')

    def set_public_processor(self, job: Job, public: bool, permitted: bool) -> None:
        changed = self.store.db.execute(
            """UPDATE jobs SET input_snapshot=jsonb_set(jsonb_set(input_snapshot,'{public_processor}',to_jsonb(%s::integer<>0),true),'{public_ai}',to_jsonb(%s::integer<>0),true)
            WHERE id=%s AND generation=%s AND status='running' AND input_snapshot IS NOT NULL""",
            (public, permitted, job.id, job.generation),
        ).rowcount
        if changed != 1:
            raise JobRejected('Attempt no longer owns this input')

    def claim_processing(self, kind: Kind, now: float) -> Job | None:
        # The common claim code retains monotonic generations and interrupted choices.
        return self.store.jobs.next_job(now, ai_only=True, processing_kind=kind)

    def _revoke_running_input(self, row: Any) -> None:
        job_write(
            self.store.db,
            """UPDATE jobs SET status='pending',generation=generation+1,input_snapshot=NULL,
            next=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN next ELSE 0 END,
            problem_since=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN problem_since ELSE NULL END,
            reason_message=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_message ELSE NULL END,
            reason_code=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_code ELSE NULL END
            WHERE id=%s AND status='running' AND generation=%s""",
            (*([self.store.wall_clock()] * 4), row['id'], row['generation']),
        )

    def revoke_changed_running_inputs(self) -> None:
        """Revoke attempts only when their public AI permission is withdrawn."""
        memberships.lock_graph(self.store.db)
        rows = self.store.db.execute("""SELECT id,kind,item,generation,input_snapshot
            FROM jobs WHERE status='running' AND kind IN ('filter','theses')""").fetchall()
        for row in rows:
            snapshot = row['input_snapshot'] or {}
            if (
                snapshot.get('public_ai')
                and snapshot.get('public_processor', True)
                and not processing_input.live_settings(self.store, row['item'])['public_ai']
            ):
                self._revoke_running_input(row)

    def invalidate_source_metadata_inputs(
        self, item: str, *, title: bool = False, preserve_cancelled: bool = False
    ) -> None:
        """Retain results but invalidate work involving changed source metadata."""
        memberships.lock_graph(self.store.db)
        target_query = """SELECT p.id,p.processing_metadata FROM publication_links l
            JOIN publications p ON p.id=l.source_publication_id WHERE l.target_publication_id=%s"""
        params: tuple[str, ...] = (item,)
        if not title:
            target_query = 'SELECT id,processing_metadata FROM publications WHERE id=%s UNION ' + target_query
            params = (item, item)
        stale_key = 'source_title_stale' if title else 'source_url_stale'
        for targets in self.store.db.row_pages(target_query, params):
            ids = [row['id'] for row in targets]
            rows = self.store.db.execute(
                """SELECT id,kind,item,generation,status,input_snapshot,payload
                FROM jobs WHERE kind IN ('filter','theses') AND item=ANY(%s)""",
                (ids,),
            ).fetchall()

            def affected(row: Any) -> bool:
                if row is None or row['item'] == item:
                    return True
                snapshot = row['input_snapshot']
                sources = snapshot.get('sources') if isinstance(snapshot, dict) else None
                return (
                    not isinstance(sources, list)
                    or any(not isinstance(source, dict) or not isinstance(source.get('id'), str) for source in sources)
                    or any(source['id'] == item for source in sources)
                )

            saved_targets: set[tuple[str, str]] = set()
            metadata_updates: list[tuple[str, str]] = []
            for target in targets:
                metadata = json.loads(target['processing_metadata'])
                updated = False
                for kind, key in (('filter', 'filter'), ('theses', 'summary')):
                    saved = metadata.get(key)
                    if isinstance(saved, dict) and saved.get('reason') != 'no_input':
                        saved_targets.add((target['id'], kind))
                        if not saved.get(stale_key):
                            saved[stale_key] = True
                            updated = True
                if updated:
                    metadata_updates.append((target['id'], json.dumps(metadata, ensure_ascii=False)))
            if metadata_updates:
                self.store.db.execute(
                    'UPDATE publications p SET processing_metadata=v.body FROM unnest(%s::text[],%s::text[]) AS v(id,body) WHERE p.id=v.id',
                    ([row[0] for row in metadata_updates], [row[1] for row in metadata_updates]),
                )
            for row in rows:
                if row['status'] == 'cancelled':
                    continue
                if row['status'] == 'running':
                    if affected(row):
                        self._revoke_running_input(row)
                elif affected(row) or (row['item'], row['kind']) in saved_targets:
                    self.store.db.execute(
                        'UPDATE jobs SET input_snapshot=NULL WHERE id=%s AND input_snapshot IS NOT NULL', (row['id'],)
                    )
            if title:
                from oko.storage.processing_batch import reconcile_settings

                reconcile_settings(self.store, ids, preserve_cancelled=preserve_cancelled)
            else:
                for target in targets:
                    self.store.processing.reconcile_accepted_item(target['id'])

    def retry_processing(self, item: str, kind: Kind) -> bool:
        db = self.store.db
        memberships.lock_graph(db)
        if not db.execute('SELECT 1 FROM jobs WHERE kind=%s AND item=%s', (kind, item)).fetchone():
            return False
        current_input = processing_input.input_hash(self.store, item, kind)
        if current_input is None:
            return False
        self.store.jobs.forget_execution(kind, item)
        job_write(
            db,
            "UPDATE jobs SET status = 'pending' , input_snapshot=jsonb_build_object('input_hash',%s::text), next = CASE WHEN wait_scope IS NOT NULL THEN next ELSE 0 END , retry_at = CASE WHEN wait_scope IS NOT NULL THEN retry_at ELSE NULL END , reason_code = NULL , reason_message = NULL , problem_since = NULL , generation = generation + 1 WHERE kind = %s AND item = %s",
            (current_input, kind, item),
        )
        if kind == 'filter':
            self.store.processing.filter_changed(item)
        return True

    def origin(self, job: Job, input_hash: str) -> dict[str, Any] | None:
        return self.store.jobs.saved_execution(job, input_hash)

    def save_origin(self, job: Job, input_hash: str, value: dict[str, Any]) -> None:
        self.store.jobs.save_execution(job, input_hash, value)

    def fail(self, job: Job, error: str, *, code: str) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Processing failure requires an owning transaction')
        valid = self.valid(job)
        collection_jobs.fail(self.store, job, AdapterIssue(code, error, AdapterErrorKind.temporary))
        if valid and job.kind == 'filter':
            self.store.processing.filter_changed(job.item)
        if not processing_input.stage_enabled(self.store, job.item, job.kind):
            job_write(
                self.store.db,
                "UPDATE jobs SET status='blocked' WHERE id=%s AND generation=%s AND status='pending'",
                (job.id, job.generation),
            )
            self.store.publications.status(job.item)

    def cancel(self, job: Job) -> None:
        self._stop_running(job, cancelled=True)

    def block(self, job: Job) -> None:
        self._stop_running(job, cancelled=False)

    def _stop_running(self, job: Job, *, cancelled: bool) -> None:
        if (cancelled and job.kind != 'discover') or (
            not cancelled and job.kind in ('fetch', 'download_media', 'filter', 'theses')
        ):
            memberships.lock_graph(self.store.db)
        transition = (
            "status = 'cancelled', generation = generation + 1, reason_code=NULL, reason_message=NULL, problem_since=NULL"
            if cancelled
            else "status = 'blocked'"
        )
        changed = job_write(
            self.store.db,
            f"UPDATE jobs SET {transition} WHERE id = %s AND generation = %s AND status = 'running'",
            (job.id, job.generation),
        ).rowcount
        if changed and job.kind == 'filter':
            self.store.processing.filter_changed(job.item)

    def manual(self, job: Job) -> bool:
        row = self.store.db.execute(
            'SELECT manual_once FROM jobs WHERE id = %s AND generation = %s', (job.id, job.generation)
        ).fetchone()
        return bool(row and row[0])

    def retry_at(self, job: Job) -> float | None:
        row = self.store.db.execute(
            'SELECT retry_at FROM jobs WHERE id = %s AND generation = %s', (job.id, job.generation)
        ).fetchone()
        return row[0] if row else None

    def suspend_removed_feed_discovery(self, feed: str) -> None:
        job_write(
            self.store.db,
            """UPDATE jobs SET status='cancelled',generation=generation+1
            WHERE kind='discover' AND item=%s AND status='pending' AND reason_message IS NULL
            AND (reason_code IS NULL OR reason_code='') AND (retry_at IS NULL OR retry_at<=%s)""",
            (feed, self.store.wall_clock()),
        )

    def consume_restored_discovery(self, job: Job) -> bool:
        return bool(
            self.store.db.execute(
                "UPDATE jobs SET payload=payload-'restore_discover' WHERE id=%s AND payload->>'restore_discover'='true'",
                (job.id,),
            ).rowcount
        )

    def restore_feed_discovery(self, feed: str) -> None:
        now = self.store.wall_clock()
        self.store.db.execute(
            "UPDATE jobs SET payload=jsonb_set(payload,'{restore_discover}','true'::jsonb) WHERE kind='discover' AND item=%s AND status='running'",
            (feed,),
        )
        job_write(
            self.store.db,
            """UPDATE jobs SET status='pending',next=CASE WHEN retry_at>%s THEN next ELSE 0 END,
            retry_at=CASE WHEN retry_at>%s THEN retry_at ELSE NULL END,
            problem_since=NULL,reason_message=NULL,reason_code=NULL
            WHERE kind='discover' AND item=%s AND status IN ('done','cancelled')""",
            (now, now, feed),
        )

    def enqueue_discovery(self, feed: str, next_at: float = 0) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Discovery scheduling requires an owning transaction')
        if self.store.db.execute('SELECT 1 FROM feeds WHERE id=%s AND deleted', (feed,)).fetchone():
            return
        # Monotonic deadlines belong to this process; persist their wall-clock
        # equivalent so a continuation keeps its remaining delay after restart.
        retry_at = self.store.wall_clock() + max(0, next_at - self.store.clock()) if next_at else None
        job_write(
            self.store.db,
            """INSERT INTO jobs(kind,item,next,retry_at,queued_wall)
            VALUES ('discover',%s,%s,%s,extract(epoch FROM clock_timestamp()))
            ON CONFLICT(kind,item) DO UPDATE SET queued_wall=excluded.queued_wall,status='pending',
                next=excluded.next,retry_at=excluded.retry_at,reason_message=NULL,reason_code=NULL,problem_since=NULL
            WHERE jobs.status='done'""",
            (feed, next_at, retry_at),
        )

    def refresh_discovery(self, feed: str) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Feed refresh requires an owning transaction')
        discovery = feed
        active = self.store.db.execute(
            "SELECT 1 FROM jobs WHERE kind = 'discover' AND item = %s AND ( status = 'running' OR ( status = 'pending' AND reason_message IS NULL AND next <= %s ) )",
            (discovery, self.store.clock()),
        ).fetchone()
        if not active:
            self.enqueue_discovery(feed)
            job_write(
                self.store.db,
                "UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , status = 'pending' , reason_code = NULL , reason_message = NULL , problem_since = NULL , next = CASE WHEN reason_code LIKE '%%FloodWaitError' OR reason_code = 'youtube-admission' OR ( wait_scope IS NOT NULL AND retry_at > %s ) THEN next ELSE 0 END , retry_at = CASE WHEN wait_scope IS NOT NULL AND retry_at > %s THEN retry_at ELSE NULL END , generation = generation + 1 WHERE kind = 'discover' AND item = %s AND status != 'running'",
                (self.store.wall_clock(), self.store.wall_clock(), discovery),
            )

    def retry_feed_fetches(self, feed: str) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Feed refresh requires an owning transaction')
        for row in self.store.db.execute(
            "SELECT i.id,j.reason_message,j.reason_code,j.status FROM publications i JOIN jobs j ON j . item = i . id AND j . kind = 'fetch' WHERE i.feed_id = %s AND j . status != 'running'",
            (feed,),
        ).fetchall():
            if (
                row['status'] == 'unavailable'
                or row['status'] == 'done'
                and row['reason_message'] is None
                and row['reason_code'] is None
            ):
                continue
            job_write(
                self.store.db,
                "UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , manual_once = CASE WHEN ( status = 'done' AND reason_message IS NOT NULL ) THEN true ELSE manual_once END , status = 'pending' , reason_code = NULL , reason_message = NULL , problem_since = NULL , next = CASE WHEN reason_code LIKE '%%FloodWaitError' OR reason_code = 'youtube-admission' OR ( wait_scope IS NOT NULL AND retry_at > %s ) THEN next ELSE 0 END , retry_at = CASE WHEN wait_scope IS NOT NULL AND retry_at > %s THEN retry_at ELSE NULL END , generation = generation + 1 WHERE kind = 'fetch' AND item = %s",
                (self.store.wall_clock(), self.store.wall_clock(), row['id']),
            )

    def retry_feed_processing(self, feed: str) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Feed refresh requires an owning transaction')
        for kind in ('filter', 'theses'):
            for row in self.store.db.execute(
                'SELECT j.item FROM jobs j JOIN publications p ON p.id=j.item WHERE p.feed_id=%s AND j.kind=%s AND j.reason_message IS NOT NULL',
                (feed, kind),
            ).fetchall():
                self.retry_processing(row[0], kind)

    def enqueue_rebuild(self, item: str) -> bool:
        memberships.lock_graph(self.store.db)
        row = self.store.db.execute(
            'SELECT id FROM publications WHERE id=%s AND feed_id IS NOT NULL', (item,)
        ).fetchone()
        if row is None:
            return False
        job_write(
            self.store.db,
            """INSERT INTO jobs(kind,item,status,queued_wall) VALUES ('rebuild',%s,'pending',extract(epoch FROM clock_timestamp()))
            ON CONFLICT(kind,item) DO UPDATE SET status='pending',generation=jobs.generation+1,
                reason_code=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_code ELSE NULL END,
                problem_since=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.problem_since ELSE NULL END,
                reason_message=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_message ELSE NULL END,
                next=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END,
                retry_at=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.retry_at ELSE NULL END""",
            (item, *([self.store.wall_clock()] * 5)),
        )
        return True

    def retry_material(self, item: str) -> bool:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Material retry requires an owning transaction')
        if not self.store._has_unviewed(item):
            return False
        self.retry_linked(item)
        self.retry_media(item, revalidate_ready=False)
        if self.store.db.execute(
            "SELECT 1 FROM publications WHERE id=%s AND status='pending_collection'", (item,)
        ).fetchone():
            self.enqueue_fetch(item)
            self.store.db.execute("UPDATE jobs SET manual_once = true WHERE kind = 'fetch' AND item = %s", (item,))
        return True

    def enqueue_fetch(self, item: str) -> None:
        memberships.lock_graph(self.store.db)
        now = self.store.wall_clock()
        job_write(
            self.store.db,
            "INSERT INTO jobs ( kind , item , queued_wall ) VALUES ( 'fetch' , %s , extract(epoch FROM clock_timestamp()) ) ON CONFLICT ( kind , item ) DO UPDATE SET queued_wall = CASE WHEN jobs.status != 'pending' THEN excluded.queued_wall ELSE jobs.queued_wall END , status = 'pending' , manual_once = false , reason_code = NULL , reason_message = NULL , problem_since = NULL , next = CASE WHEN jobs . reason_code LIKE '%%FloodWaitError' OR ( jobs . wait_scope IS NOT NULL AND jobs . retry_at > %s ) THEN jobs . next ELSE 0 END , retry_at = CASE WHEN jobs . reason_code LIKE '%%FloodWaitError' OR ( jobs . wait_scope IS NOT NULL AND jobs . retry_at > %s ) THEN jobs . retry_at ELSE NULL END , generation = jobs . generation + 1",
            (item, now, now),
        )

    def next_job(
        self,
        now: float,
        source_feed: str = '',
        feeds: list[str] | None = None,
        ai_only: bool = False,
        media_only: bool = False,
        captions_only: bool = False,
        dependency_feeds: list[str] | None = None,
        processing_kind: str | None = None,
        invalid_history_feeds: list[str] | None = None,
    ) -> Job | None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Job claim requires an owning transaction')
        return self._claim(
            self._candidate_job(
                now,
                source_feed=source_feed,
                feeds=feeds,
                ai_only=ai_only,
                media_only=media_only,
                captions_only=captions_only,
                dependency_feeds=dependency_feeds,
                processing_kind=processing_kind,
                invalid_history_feeds=invalid_history_feeds,
            )
        )

    def has_due_job(self, now: float, **options: Any) -> bool:
        return self._candidate_job(now, **options) is not None

    def _candidate_job(
        self,
        now: float,
        source_feed: str = '',
        feeds: list[str] | None = None,
        ai_only: bool = False,
        media_only: bool = False,
        captions_only: bool = False,
        dependency_feeds: list[str] | None = None,
        processing_kind: str | None = None,
        invalid_history_feeds: list[str] | None = None,
    ) -> Row | None:
        invalid_history = invalid_history_feeds or []
        if media_only and not ai_only:
            if processing_kind is not None:
                return None
            available = feeds if feeds is not None else [source_feed]
            dependencies = available if dependency_feeds is None else dependency_feeds
            return self._media_candidate(now, available, dependencies, captions_only)
        query = "SELECT * FROM jobs WHERE status = 'pending' AND next <= %s AND NOT ( coalesce ( reason_code , '' ) = 'ai-permission' AND reason_message IS NOT NULL )"
        if processing_kind is not None:
            query += ' AND kind=' + ("'filter'" if processing_kind == 'filter' else "'theses'")
        if ai_only:
            query += """ AND kind IN ('filter','theses') AND NOT EXISTS (SELECT 1 FROM publications i WHERE i.id=jobs.item AND i.platform IS NOT NULL
                AND NOT ((jobs.kind='filter' AND i.status IN ('pending_filtering','filter_out'))
                      OR (jobs.kind='theses' AND (i.status IN ('pending_summary','ready')
                          OR i.status='pending_filtering'))))"""
        elif media_only:
            available = feeds if feeds is not None else [source_feed]
            placeholders = ','.join('%s' for _ in available) or "''"
            dependencies = available if dependency_feeds is None else dependency_feeds
            dependency_keys = ','.join('%s' for _ in dependencies) or "''"
            # Follow only dependencies of the requested roots.
            query += f""" AND kind='download_media' AND item IN (
                SELECT m.id FROM publications i JOIN media_files m ON m.publication_id=i.id
                    WHERE i.feed_id IN ({placeholders})
                UNION SELECT m.id FROM publications root JOIN (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) owner ON owner.id=root.id JOIN publication_links l ON l.source_publication_id=root.id
                    JOIN publications i ON i.id=l.target_publication_id JOIN media_files m ON m.publication_id=i.id
                    WHERE owner.feed_id IN ({dependency_keys}) AND NOT EXISTS (SELECT 1 FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) own WHERE own.id=i.id))"""
        else:
            available = feeds if feeds is not None else [source_feed]
            placeholders = ','.join('%s' for _ in available) or "''"
            dependencies = available if dependency_feeds is None else dependency_feeds
            dependency_keys = ','.join('%s' for _ in dependencies) or "''"
            discover = [feed for feed in available if feed not in invalid_history]
            discover_keys = ','.join('%s' for _ in discover) or "''"
            query += f""" AND kind IN ('discover','fetch','rebuild') AND id IN (WITH allowed AS MATERIALIZED (
                SELECT id FROM jobs WHERE status='pending' AND kind = 'discover' AND item IN ({discover_keys})
                UNION SELECT id FROM jobs WHERE status='pending' AND kind IN ('fetch','rebuild') AND item IN (
                    SELECT own.id FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) owner JOIN publications own ON own.id=owner.id
                        WHERE owner.feed_id IN ({placeholders})
                    UNION SELECT i.id FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) owner JOIN publications root ON root.id=owner.id
                        JOIN publication_links l ON l.source_publication_id=root.id JOIN publications i ON i.id=l.target_publication_id
                        WHERE owner.feed_id IN ({dependency_keys})
                        AND NOT EXISTS (SELECT 1 FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) m WHERE m.id=i.id))) SELECT id FROM allowed)"""
        if media_only:
            subtitles = "SELECT 1 FROM media_files m JOIN publications i ON i . id = m . publication_id JOIN jsonb_array_elements(CASE WHEN jsonb_typeof(i.content::jsonb->'blocks')='array' THEN i.content::jsonb->'blocks' ELSE '[]'::jsonb END) b(value) ON b.value->>'media_id' = m.id WHERE m . id = jobs . item AND i . platform = 'youtube' AND b.value->>'role' = 'subtitles'"
            query += ' AND ' + ('EXISTS' if captions_only else 'NOT EXISTS') + ' (' + subtitles + ')'
        # The worker's damaged-feed set is only a hint: repair can pause a
        # history before the next poll. Recheck those feeds against current data.
        invalid_for_fetch = (
            sorted(
                self.store.subscriptions.history.invalid_feeds(invalid_history, require_rows=True, allow_deferred=True)
            )
            if invalid_history and not ai_only and not media_only
            else []
        )
        blocked_history = """SELECT m.item FROM history_members m JOIN initial_history h ON h.feed=m.feed
            WHERE NOT (m.feed=ANY(%s)) AND CASE
                WHEN NOT pg_input_is_valid(h.selection, 'jsonb') THEN FALSE
                WHEN jsonb_typeof(h.selection::jsonb) IS DISTINCT FROM 'object'
                    OR h.selection::jsonb->>'mode' IS DISTINCT FROM 'count'
                    OR jsonb_typeof(h.selection::jsonb->'count') IS DISTINCT FROM 'number'
                    OR (h.selection::jsonb->>'count') !~ '^[1-9][0-9]*$' THEN FALSE
                ELSE h.paused=1 OR (h.scan_complete=0 AND (h.selection::jsonb->>'mode'='count'
                    OR h.feed IN (SELECT id FROM feeds WHERE transport='rss'))) END"""
        # PostgreSQL primary keys reject NULL history memberships. A malformed
        # fetch without an item is never dispatchable; valid work uses the index.
        query += f""" AND NOT (kind='fetch' AND
            (jobs.item IS NULL OR EXISTS ({blocked_history} AND m.item=jobs.item OFFSET 0)))"""
        query += " ORDER BY CASE WHEN kind='discover' THEN 1 WHEN kind='filter' THEN 2 ELSE 3 END,id LIMIT 1"
        params = (
            (now,)
            if ai_only
            else (now, *available, *dependencies)
            if media_only
            else (now, *discover, *available, *dependencies)
        ) + (invalid_for_fetch,)
        row = self.store.db.execute(query, params).fetchone()
        return row

    def _media_candidate(self, now: float, feeds: list[str], dependencies: list[str], captions: bool) -> Row | None:
        # Avoid walking every publication and media file when no due download
        # exists anywhere. The scoped query below remains authoritative when it does.
        if not self.store.db.execute(
            "SELECT 1 FROM jobs WHERE kind='download_media' AND status='pending' AND next<=%s AND NOT (coalesce(reason_code,'')='ai-permission' AND reason_message IS NOT NULL) LIMIT 1",
            (now,),
        ).fetchone():
            return None
        # LATERAL keeps the indexed search scoped to each selected publication.
        # Each media identity has one job of this kind. Keep parameterized
        # index probes instead of joining the entire foreign pending archive.
        caption = """EXISTS (SELECT 1 FROM publications own,
            LATERAL jsonb_array_elements(own.content::jsonb->'blocks') block
            WHERE own.id=m.publication_id AND own.platform='youtube'
                AND block->>'media_id'=m.id AND block->>'role'='subtitles')"""
        query = (
            """WITH selected AS MATERIALIZED (
            SELECT i.id FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) owner JOIN publications i ON i.id=owner.id
            WHERE owner.feed_id=ANY(%s)
            UNION SELECT article.id FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) owner JOIN publications root ON root.id=owner.id
            JOIN publication_links link ON link.source_publication_id=root.id JOIN publications article ON article.id=link.target_publication_id
            WHERE owner.feed_id=ANY(%s)
                AND NOT EXISTS (SELECT 1 FROM (SELECT id,feed_id FROM publications WHERE feed_id IS NOT NULL) m WHERE m.id=article.id))
            SELECT candidate.* FROM selected
            CROSS JOIN LATERAL (
                SELECT id,publication_id FROM media_files
                WHERE publication_id=selected.id OFFSET 0
            ) m
            CROSS JOIN LATERAL (
                WITH matching AS MATERIALIZED (
                    SELECT * FROM jobs WHERE item=m.id AND kind='download_media'
                ) SELECT j.* FROM matching j
                WHERE j.status='pending' AND j.next<=%s
                    AND NOT (coalesce(j.reason_code,'')='ai-permission' AND j.reason_message IS NOT NULL)
                    AND """
            + (caption if captions else 'NOT ' + caption)
            + """
                OFFSET 0
            ) candidate ORDER BY candidate.id LIMIT 1"""
        )
        return self.store.db.execute(query, (feeds, dependencies, now)).fetchone()

    def _claim(self, row: Row | None) -> Job | None:
        if not row:
            return None
        if row['kind'] in ('fetch', 'download_media', 'filter', 'theses'):
            memberships.lock_graph(self.store.db)
        # Keep dispatch generations monotonic even when every old job was removed.
        claimed = job_write(
            self.store.db,
            """UPDATE jobs SET status='running',attempt=attempt+1,generation=1+greatest(generation,
                coalesce((SELECT value::bigint FROM state WHERE key='job-dispatch-generation'),0))
            WHERE id=%s AND status='pending' AND generation=%s RETURNING id,kind,item,generation""",
            (row['id'], row['generation']),
        ).fetchone()
        if claimed is None:
            return None
        self.store.db.execute(
            "INSERT INTO state VALUES ( 'job-dispatch-generation' , %s ) ON CONFLICT ( key ) DO UPDATE SET value = excluded . value",
            (str(claimed['generation']),),
        )
        if claimed['kind'] == 'filter':
            self.store.processing.filter_changed(claimed['item'])
        return Job(claimed['id'], claimed['kind'], claimed['item'], claimed['generation'])

    def retry(
        self,
        job: Job,
        now: float,
        error: str,
        delay: float = 1,
        *,
        code: str | None = None,
        terminal: bool = False,
        issue: AdapterIssue | None = None,
    ) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Job retry requires an owning transaction')
        try:
            self._retry(job, now, error, delay, code=code, terminal=terminal, issue=issue)
        except BaseException:
            if self.store.db.transaction_depth:
                self.store.db.transaction_failed = True
            raise

    def _retry(
        self,
        job: Job,
        now: float,
        error: str,
        delay: float = 1,
        *,
        code: str | None = None,
        terminal: bool = False,
        issue: AdapterIssue | None = None,
    ) -> None:
        if job.kind in ('discover', 'fetch', 'rebuild', 'filter', 'theses'):
            valid = self.valid(job)
            collection_jobs.fail(
                self.store,
                job,
                issue
                or AdapterIssue(
                    code or 'collection-failed',
                    error,
                    AdapterErrorKind.permanent if terminal else AdapterErrorKind.temporary,
                ),
            )
            if valid and job.kind == 'filter':
                self.store.processing.filter_changed(job.item)
            if valid and not self.valid(job):
                self._complete_collection_outcome(job)
            return
        memberships.lock_graph(self.store.db)
        job_write(
            self.store.db,
            'UPDATE jobs SET status = %s , next = %s , reason_message = %s , reason_code = %s , problem_since = '
            + problem_since()
            + " WHERE id = %s AND generation = %s AND status = 'running'",
            (
                'failed' if terminal else 'pending',
                0 if code == 'ai-permission' else now + delay,
                error,
                code or job.kind,
                code or job.kind,
                job.id,
                job.generation,
            ),
        )

    def interrupted(self, feeds: set[str] | None = None) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Job interruption requires an owning transaction')
        selection = "status='running'"
        params: tuple[str, ...] = ()
        if feeds is not None:
            placeholders = ','.join('%s' for _ in feeds) or "''"
            owner_query = f'SELECT id FROM publications WHERE feed_id IN ({placeholders})'
            selection += f' AND (item IN ({placeholders}) OR item IN ({owner_query}) OR item IN (SELECT m.id FROM media_files m JOIN ({owner_query}) owner ON owner.id=m.publication_id))'
            params = (*feeds, *feeds, *feeds)

        memberships.lock_graph(self.store.db)
        # A configuration cancellation is not a failed discovery request.
        job_write(
            self.store.db,
            f"UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , status = 'pending' , generation = generation + 1 , next = CASE WHEN wait_scope IS NULL THEN 0 ELSE next END , retry_at = CASE WHEN wait_scope IS NULL THEN NULL ELSE retry_at END WHERE kind = 'discover' AND {selection}",
            params,
        )
        collection_jobs.interrupt(self.store, feeds, backoff=False)
        changed = job_write(
            self.store.db,
            f"UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , status='pending', generation=generation+1 WHERE {selection} RETURNING kind,item",
            params,
        ).fetchall()
        for row in changed:
            if row['kind'] == 'filter':
                self.store.processing.filter_changed(row['item'])

    def saved_execution(self, job: Job, input_hash: str) -> dict[str, Any] | None:
        row = self.store.db.execute(
            "SELECT execution_settings->'parameters' FROM jobs WHERE id=%s AND execution_settings->>'generation'=%s::text AND input_snapshot->>'input_hash'=%s",
            (job.id, job.generation, input_hash),
        ).fetchone()
        return dict(row[0]) if row and row[0] is not None else None

    def save_execution(self, job: Job, input_hash: str, origin: dict[str, Any]) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Execution settings require an owning transaction')
        changed = self.store.db.execute(
            """UPDATE jobs SET execution_settings=jsonb_build_object(
            'generation',%s::bigint,'parameters',%s::jsonb)
            WHERE id=%s AND generation=%s AND status='running'""",
            (job.generation, json.dumps(origin), job.id, job.generation),
        ).rowcount
        if changed != 1:
            raise JobRejected('Attempt no longer owns this job')

    def forget_execution(self, kind: str, item: str) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Execution settings require an owning transaction')
        self.store.db.execute('UPDATE jobs SET execution_settings=NULL WHERE kind=%s AND item=%s', (kind, item))

    def prepare_youtube(self, feed: str, want_captions: bool) -> None:
        if not self.store.db.transaction_depth:
            raise RuntimeError('YouTube preparation requires an owning transaction')
        if not want_captions:
            memberships.lock_graph(self.store.db)
            job_write(
                self.store.db,
                "UPDATE jobs SET status='cancelled', generation=generation+1, reason_message=NULL, reason_code=NULL, problem_since=NULL WHERE kind = 'download_media' AND status IN ( 'pending' , 'running' ) AND item IN ( SELECT m.id FROM media_files m JOIN (SELECT id FROM publications WHERE feed_id=%s) owner ON owner.id=m.publication_id WHERE m.resource_key = 'youtube:subtitles' )",
                (feed,),
            )
            return
        # This runs in the reader loop. Admission needs only the saved caption
        # state, not a reader material with filters, theses and provenance.
        rows = self.store.db.execute(
            "SELECT items.id , items.platform , items.content FROM publications items WHERE items.feed_id = %s AND items.content ? 'blocks' AND NOT EXISTS ( SELECT 1 FROM jobs WHERE kind = 'fetch' AND item = items . id AND status IN ( 'pending' , 'running' ) )",
            (feed,),
        ).fetchall()
        for row in rows:
            content = saved_content(row['content'], mutable=True)
            subtitles = youtube_media.subtitle_id(content)
            if subtitles is None:
                continue
            if youtube_media.subtitle_state(self.store, content, row['id']) == 'not_requested':
                job_write(
                    self.store.db,
                    """INSERT INTO jobs(kind,item,status,queued_wall)
                    VALUES ('download_media',%s,'pending',extract(epoch FROM clock_timestamp()))
                    ON CONFLICT(kind,item) DO UPDATE SET status='pending',generation=jobs.generation+1,
                      reason_code=NULL,reason_message=NULL,problem_since=NULL,
                      next=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END
                    WHERE jobs.status='cancelled'""",
                    (subtitles, self.store.wall_clock()),
                )
                self.store.processing.reconcile_accepted_item(row['id'])

    @contextmanager
    def transaction(self, admitted: Callable[[], bool]) -> Iterator[None]:
        with transaction(self.store.db, admitted=admitted):
            yield

    def checkpoint(self, name: str) -> None:
        self.store.fault(name)

    def mark_media_unavailable(self, identity: str, code: str, message: str) -> None:
        """Record a durable media failure inside the collection transaction."""
        if not self.store.db.in_transaction or not self.store.db.transaction_depth:
            raise RuntimeError('Media failure requires an owning transaction')
        db = self.store.db
        changed = job_write(
            db,
            """INSERT INTO jobs(kind,item,status,reason_code,reason_message,problem_since)
            SELECT 'download_media',id,'unavailable',%s,%s,current_setting('oko.wall')::double precision FROM media_files WHERE id=%s
            ON CONFLICT(kind,item) DO UPDATE SET status='unavailable',generation=jobs.generation+1,
                reason_code=excluded.reason_code,
                reason_message=excluded.reason_message,problem_since="""
            + problem_since('excluded.reason_code'),
            (code, message, identity),
        )
        if not changed.rowcount:
            raise JobRejected('Media target no longer exists')

    def fail_media(self, job: Job, issue: AdapterIssue) -> None:
        if issue.kind == AdapterErrorKind.media_changed:
            issue = AdapterIssue(
                'media-metadata-changed',
                issue.message,
                AdapterErrorKind.unavailable,
                issue.publication,
                issue.media_key,
            )
        collection_jobs.fail(self.store, job, issue)

    def defer_captions(self, job: Job, now: float, delay: float, reason: str) -> None:
        memberships.lock_graph(self.store.db)
        job_write(
            self.store.db,
            "UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , status = 'pending' , next = %s , reason_code = NULL , reason_message = %s , problem_since = "
            + problem_since('NULL')
            + " WHERE id = %s AND generation = %s AND status = 'running'",
            (now + max(0.05, delay), reason, job.id, job.generation),
        )

    def collection_start(self, job: Job, feed: str) -> dict[str, Any]:
        return self.store.collection_status.start(job, feed)

    def collection_finish(
        self, job: Job, feed: str, saved: dict[str, Any], elapsed: float, observation: dict[str, Any]
    ) -> None:
        self.store.collection_status.finish(job, feed, saved, elapsed, observation)

    def collection_interrupt(self, job: Job, feed: str, saved: dict[str, Any], elapsed: float) -> None:
        self.store.collection_status.interrupt(job, feed, saved, elapsed)

    def begin_collection_effects(self, effects: CollectionEffects, job: Job) -> CollectionApplicationState:
        db = self.store.db
        if not db.in_transaction or not db.transaction_depth:
            raise RuntimeError('Collection effects require an owning transaction')
        memberships.lock_graph(db)
        context = db.transaction_context
        captures: dict[int, tuple[CollectionEffects, CollectionDiagnostics, Job, dict[str, Any]]] = (
            context.resources.get(_COLLECTION_CAPTURES, {}) if context is not None else {}
        )
        registered = captures.get(id(effects))
        if registered is None or registered[0] is not effects:
            raise RuntimeError('Collection effects have no capture in this transaction')
        if job != registered[2] or not self.valid(job):
            raise JobRejected('Collection Job does not own this result')
        return CollectionApplicationState(effects, registered[1], registered[3])

    def reject_collection_effects(self) -> None:
        if self.store.db.transaction_depth:
            self.store.db.transaction_failed = True

    def _check_collection_effects(self, effects: CollectionEffects, state: CollectionApplicationState) -> None:
        context = self.store.db.transaction_context
        captures = context.resources.get(_COLLECTION_CAPTURES, {}) if context is not None else {}
        registered = captures.get(id(effects))
        if (
            not self.store.db.transaction_depth
            or state.effects is not effects
            or not registered
            or registered[3] is not state.capture_state
        ):
            raise RuntimeError('Collection effects require their owning transaction')

    def schedule_collection_effects(self, effects: CollectionEffects, state: CollectionApplicationState) -> None:
        self._check_collection_effects(effects, state)
        db = self.store.db
        for item in effects.invalidated_fetch:
            running = db.execute(
                "SELECT id,generation FROM jobs WHERE kind='fetch' AND item=%s AND status='running'", (item,)
            ).fetchone()
            if running:
                self.cancel(Job(running['id'], 'fetch', item, running['generation']))
                if item in effects.fetch:
                    effects.fetch[item] = True
        for item, changed in effects.fetch.items():
            if changed:
                self.enqueue_fetch(item)
            else:
                job_write(
                    db,
                    "INSERT INTO jobs ( kind , item , queued_wall ) VALUES ( 'fetch' , %s , extract(epoch FROM clock_timestamp()) ) ON CONFLICT ( kind , item ) DO UPDATE SET queued_wall = CASE WHEN jobs.kind IN ('discover','fetch','download_media') AND jobs.status != 'pending' THEN excluded.queued_wall ELSE jobs.queued_wall END , status = 'pending' , next = 0 , reason_code = NULL , reason_message = NULL , problem_since = NULL , generation = jobs . generation + 1 WHERE jobs . status = 'done' AND ( jobs . reason_message IS NULL OR jobs . reason_code IS NULL )",
                    (item,),
                )
        for item in effects.media:
            self.schedule_media(item)

    def complete_collection_effects(self, effects: CollectionEffects, state: CollectionApplicationState) -> None:
        self._check_collection_effects(effects, state)
        self.store.fault('collection_effects_before_completion')
        state.capture_state['applied'] = True
        context = self.store.db.transaction_context
        if context is not None:
            context.resources.get(_COLLECTION_CAPTURES, {}).pop(id(effects), None)

    def change_adapter(self, feed: str) -> None:
        db = self.store.db
        memberships.lock_graph(db)
        job_write(
            db,
            "UPDATE jobs SET status='cancelled', generation=generation+1, reason_message=NULL, reason_code=NULL, problem_since=NULL, retry_at = NULL , retry_delay = 0 , wait_scope = NULL , next = 0 WHERE kind = 'download_media' AND item IN ( SELECT m.id FROM media_files m JOIN (SELECT id FROM publications WHERE feed_id=%s) owner ON owner.id=m.publication_id )",
            (feed,),
        )
        job_write(
            db,
            "INSERT INTO jobs ( kind , item , queued_wall ) SELECT 'fetch' , items.id , extract(epoch FROM clock_timestamp()) FROM publications items WHERE items.feed_id = %s ON CONFLICT ( kind , item ) DO UPDATE SET queued_wall = CASE WHEN jobs.kind IN ('discover','fetch','download_media') AND jobs.status != 'pending' THEN excluded.queued_wall ELSE jobs.queued_wall END , status = 'pending' , generation = jobs . generation + 1 , next = 0 , retry_at = NULL , retry_delay = 0 , wait_scope = NULL , reason_message = NULL , reason_code = NULL , problem_since = NULL",
            (feed,),
        )
        self.enqueue_discovery(feed)

    def schedule_media(self, item: str) -> None:
        memberships.lock_graph(self.store.db)
        db = self.store.db
        job_write(
            db,
            "UPDATE jobs SET status='cancelled',generation=generation+1,reason_code=NULL,reason_message=NULL,problem_since=NULL WHERE kind = 'download_media' AND status IN ( 'pending' , 'running' ) AND item IN ( SELECT id FROM media_files WHERE publication_id = %s AND status = 'unavailable' )",
            (item,),
        )
        for row in db.execute(
            "SELECT j.id,j.item FROM jobs j JOIN media_files m ON m.id=j.item WHERE j.kind='download_media' AND j.status='unavailable' AND j.reason_code='media-metadata-changed' AND m.publication_id=%s AND m.status='ready'",
            (item,),
        ).fetchall():
            if self.store.media.file(item, row['item']) is None:
                continue
            job_write(
                db,
                "UPDATE jobs SET status='done',reason_code=NULL,reason_message=NULL,problem_since=NULL WHERE id=%s AND status='unavailable' AND reason_code='media-metadata-changed'",
                (row['id'],),
            )
        owner = db.execute('SELECT feed_id FROM publications WHERE id=%s', (item,)).fetchone()
        captions_allowed = bool(
            owner and owner['feed_id'] and self.store.subscriptions.youtube_theses(owner['feed_id'])
        )
        for row in db.execute(
            "SELECT id,resource_key FROM media_files WHERE publication_id=%s AND status='pending_download'",
            (item,),
        ).fetchall():
            if row['resource_key'] == 'youtube:subtitles' and not captions_allowed:
                continue
            now, wall = self.store.clock(), self.store.wall_clock()
            job_write(
                db,
                "INSERT INTO jobs ( kind , item , queued_wall ) VALUES ( 'download_media' , %s , extract(epoch FROM clock_timestamp()) ) ON CONFLICT ( kind , item ) DO UPDATE SET queued_wall = CASE WHEN jobs.kind IN ('discover','fetch','download_media') AND jobs.status != 'pending' THEN excluded.queued_wall ELSE jobs.queued_wall END , status = 'pending' , generation = jobs . generation + 1 , reason_code = NULL , reason_message = NULL , problem_since = NULL , next = %s + greatest ( jobs . retry_delay , coalesce ( jobs . retry_at , 0 ) - %s , 0 ) , retry_at = greatest ( coalesce ( jobs . retry_at , 0 ) , %s + jobs . retry_delay ) , wait_scope = CASE WHEN jobs . retry_at > %s THEN jobs . wait_scope ELSE NULL END WHERE (jobs . status IN ( 'cancelled' , 'done' ) OR (jobs.status='unavailable' AND jobs.reason_code='media-metadata-changed'))",
                (row['id'], now, wall, wall, wall),
            )

    def retry_media(self, item: str, *, revalidate_ready: bool = True) -> None:
        """Manual retry preserves source deadlines and the accumulated backoff."""
        store = self.store
        memberships.lock_graph(store.db)
        owner = store.db.execute('SELECT platform,feed_id FROM publications WHERE id=%s', (item,)).fetchone()
        captions_allowed = (
            not owner or owner['platform'] != 'youtube' or store.subscriptions.youtube_theses(owner['feed_id'])
        )
        from oko.storage.media_paths import existing_file

        for file in store.media.publication_rows(item):
            if file['status'] != 'ready' or existing_file(store.root, file['storage_key']) is not None:
                continue
            store.db.execute(
                "UPDATE media_files SET status='pending_download',storage_key=NULL WHERE id=%s AND status='ready'",
                (file['id'],),
            )
            job_write(
                store.db,
                """INSERT INTO jobs(kind,item,status,queued_wall) VALUES ('download_media',%s,'pending',extract(epoch FROM clock_timestamp()))
                ON CONFLICT(kind,item) DO UPDATE SET status='pending',generation=jobs.generation+1,
                  queued_wall=excluded.queued_wall,
                  next=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.next ELSE 0 END,
                  retry_at=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.retry_at ELSE NULL END,
                  reason_code=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_code ELSE NULL END,
                  problem_since=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.problem_since ELSE NULL END,
                  reason_message=CASE WHEN jobs.wait_scope IS NOT NULL AND jobs.retry_at>%s THEN jobs.reason_message ELSE NULL END""",
                (file['id'], *([store.wall_clock()] * 5)),
            )
        rows = store.db.execute(
            """SELECT j.id,j.item,j.next,j.retry_at,j.wait_scope,m.resource_key,m.status AS media_status
                FROM jobs j JOIN media_files m ON m.id=j.item
                WHERE m.publication_id=%s AND j.kind='download_media'
                  AND (j.status IN ('failed','unavailable','pending') OR j.status='done' AND m.status='unavailable')""",
            (item,),
        ).fetchall()
        for row in rows:
            if (
                row['media_status'] == 'ready'
                and not revalidate_ready
                or row['resource_key'] == 'youtube:subtitles'
                and not captions_allowed
            ):
                continue
            waiting = bool(row['wait_scope'] and row['retry_at'] and row['retry_at'] > store.wall_clock())
            job_write(
                store.db,
                "UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , status = 'pending' , generation = generation + 1 , next = %s , retry_at = %s , reason_code = NULL , reason_message = NULL , problem_since = NULL WHERE id = %s",
                (row['next'] if waiting else 0, row['retry_at'] if waiting else None, row['id']),
            )
            store.db.execute(
                "UPDATE media_files SET status = 'pending_download' WHERE id = %s AND status != 'ready'", (row['item'],)
            )
        if rows:
            store.processing.reconcile_accepted_item(item)

    def retry_linked(self, item: str) -> None:
        for row in self.store.db.execute(
            'SELECT p.id,p.status FROM publication_links l JOIN publications p ON p.id=l.target_publication_id WHERE l.source_publication_id=%s',
            (item,),
        ).fetchall():
            if row['status'] == 'pending_collection':
                self.enqueue_fetch(row['id'])
                self.store.db.execute(
                    "UPDATE jobs SET manual_once = true WHERE kind = 'fetch' AND item = %s", (row['id'],)
                )
            self.retry_media(row['id'], revalidate_ready=False)

    def cancel_history(self, feed: str) -> None:
        memberships.lock_graph(self.store.db)
        job_write(
            self.store.db,
            "UPDATE jobs SET status = 'cancelled' , generation = generation + 1 , reason_code = NULL , reason_message = NULL , problem_since = NULL WHERE kind = 'fetch' AND status <> 'done' AND item IN ( SELECT item FROM history_members WHERE feed = %s )",
            (feed,),
        )

    def backfill_processing_steps(self) -> Iterator[None]:
        if not self.store.db.transaction_depth:
            raise RuntimeError('Input recovery requires an owning transaction')
        for kind in ('filter', 'theses'):
            # The partial index excludes unrelated completed work.
            identities = [
                row[0]
                for row in self.store.db.execute(
                    "SELECT id FROM jobs WHERE kind=%s AND input_snapshot IS NOT NULL AND (payload::jsonb->>'input_revision') IS NULL",
                    (kind,),
                )
            ]
            for identity in identities:
                if not self.store.db.transaction_depth:
                    raise RuntimeError('Input recovery requires an owning transaction')
                row = self.store.db.execute(
                    "SELECT id,item,input_snapshot->>'input_hash' AS input_hash FROM jobs WHERE id=%s AND kind=%s AND input_snapshot IS NOT NULL AND (payload::jsonb->>'input_revision') IS NULL",
                    (identity, kind),
                ).fetchone()
                if row is not None and row['input_hash'] == processing_input.input_hash(self.store, row['item'], kind):
                    revision = processing_input.revision(self.store, row['item'])
                    self.store.db.execute(
                        "UPDATE jobs SET payload=jsonb_set(payload,'{input_revision}',to_jsonb(%s::text)) WHERE id=%s",
                        (revision, row['id']),
                    )
                yield

    def replace_media_input(self, job: Job) -> None:
        memberships.lock_graph(self.store.db)
        job_write(
            self.store.db,
            """UPDATE jobs SET queued_wall=CASE WHEN kind IN ('discover','fetch','download_media') AND status<>'pending'
                THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END,
                status='pending', generation=generation+1,
                next=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN next ELSE 0 END,
                problem_since=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN problem_since ELSE NULL END,
                reason_message=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_message ELSE NULL END,
                reason_code=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_code ELSE NULL END
                WHERE id=%s AND generation=%s AND status='running'""",
            (*([self.store.wall_clock()] * 4), job.id, job.generation),
        )

    def invalidate_processing(self, feeds: set[str] | None = None) -> None:
        """Revoke stale active attempts using current facts and Job generations."""
        memberships.lock_graph(self.store.db)
        rows = self.store.db.execute(
            """SELECT j.id,j.item,j.payload
            FROM jobs j JOIN publications p ON p.id=j.item
            WHERE j.kind IN ('filter','theses')
            AND (j.status IN ('pending','running','blocked','failed','unavailable') OR j.reason_code='processor-config')
            AND (%s::text[] IS NULL OR p.feed_id=ANY(%s::text[]) OR EXISTS (
                SELECT 1 FROM publication_links l JOIN publications target ON target.id=l.target_publication_id
                WHERE l.source_publication_id=p.id AND target.feed_id=ANY(%s::text[])))""",
            (list(feeds) if feeds is not None else None,) * 3,
        ).fetchall()
        stale = []
        for start in range(0, len(rows), 400):
            batch = rows[start : start + 400]
            identities = {row['item'] for row in batch if row['item']}
            revisions = {}
            if identities:
                with material_read.material_inputs(self.store.db, identities):
                    revisions = {identity: processing_input.revision(self.store, identity) for identity in identities}
            for row in batch:
                current = revisions.get(row['item'])
                if (
                    row['payload'].get('input_revision') != current
                    and row['payload'].get('preserved_source_revision') != current
                ):
                    stale.append(row)
        if not stale:
            return
        ids = [row['id'] for row in stale]
        changed = job_write(
            self.store.db,
            """UPDATE jobs SET
            status=CASE WHEN status='running' THEN 'pending' ELSE status END,generation=generation+1,
            problem_since=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN problem_since ELSE NULL END,
            reason_message=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_message ELSE NULL END,
            reason_code=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_code ELSE NULL END,
            next=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN next ELSE 0 END,
            retry_at=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN retry_at ELSE NULL END
            WHERE id=ANY(%s) RETURNING kind,item""",
            (*([self.store.wall_clock()] * 5), ids),
        ).fetchall()
        for row in changed:
            if row['kind'] == 'filter':
                self.store.processing.filter_changed(row['item'])
