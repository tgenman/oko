"""Attempt identity, conditional transitions and saved execution parameters."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from oko.collection.adapters import AdapterErrorKind, AdapterIssue
from oko.domain.collection import CollectionEffects
from oko.domain.job import Job
from oko.storage.database import Connection, Row, expect_row
from oko.storage.transaction import lock_graph, require_transaction, require_write, transaction
from oko.storage.work import transitions
from oko.storage.work.collection_diagnostics import CollectionDiagnostics
from oko.storage.work.job_writes import execute as job_write
from oko.storage.work.job_writes import problem_since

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


@dataclass(eq=False)
class JobRepository:
    db: Connection
    wall_clock: Callable[[], float]
    clock: Callable[[], float]
    fault: Callable[[str], None]

    def begin_collection(self, job: Job) -> None:
        db = self.db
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
        context = self.db.transaction_context
        if not self.db.in_transaction or not self.db.transaction_depth or context is None:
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
        context = self.db.transaction_context
        if context is None:
            raise RuntimeError('Collection Job requires an owning transaction')
        outcomes: dict[Job, bool] = context.resources.setdefault(_COLLECTION_OUTCOMES, {})
        outcomes[job] = False

    def complete_collection_outcome(self, job: Job) -> None:
        context = self.db.transaction_context
        if context is not None:
            outcomes: dict[Job, bool] = context.resources.get(_COLLECTION_OUTCOMES, {})
            if job in outcomes:
                outcomes[job] = True

    def valid(self, job: Job) -> bool:
        row = self.db.execute('SELECT status , generation , kind , item FROM jobs WHERE id = %s', (job.id,)).fetchone()
        return bool(
            row
            and row['status'] == 'running'
            and row['generation'] == job.generation
            and row['kind'] == job.kind
            and row['item'] == job.item
        )

    def set_public_processor(self, job: Job, public: bool, permitted: bool) -> None:
        changed = self.db.execute(
            """UPDATE jobs SET input_snapshot=jsonb_set(jsonb_set(input_snapshot,'{public_processor}',to_jsonb(%s::integer<>0),true),'{public_ai}',to_jsonb(%s::integer<>0),true)
            WHERE id=%s AND generation=%s AND status='running' AND input_snapshot IS NOT NULL""",
            (public, permitted, job.id, job.generation),
        ).rowcount
        if changed != 1:
            raise JobRejected('Attempt no longer owns this input')

    def revoke_running_input(self, row: Any) -> None:
        job_write(
            self.db,
            """UPDATE jobs SET status='pending',generation=generation+1,input_snapshot=NULL,
            next=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN next ELSE 0 END,
            problem_since=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN problem_since ELSE NULL END,
            reason_message=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_message ELSE NULL END,
            reason_code=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_code ELSE NULL END
            WHERE id=%s AND status='running' AND generation=%s""",
            (*([self.wall_clock()] * 4), row['id'], row['generation']),
        )

    def manual(self, job: Job) -> bool:
        row = self.db.execute(
            'SELECT manual_once FROM jobs WHERE id = %s AND generation = %s', (job.id, job.generation)
        ).fetchone()
        return bool(row and row[0])

    def retry_at(self, job: Job) -> float | None:
        row = self.db.execute(
            'SELECT retry_at FROM jobs WHERE id = %s AND generation = %s', (job.id, job.generation)
        ).fetchone()
        return row[0] if row else None

    def suspend_removed_feed_discovery(self, feed: str) -> None:
        job_write(
            self.db,
            """UPDATE jobs SET status='cancelled',generation=generation+1
            WHERE kind='discover' AND item=%s AND status='pending' AND reason_message IS NULL
            AND (reason_code IS NULL OR reason_code='') AND (retry_at IS NULL OR retry_at<=%s)""",
            (feed, self.wall_clock()),
        )

    def consume_restored_discovery(self, job: Job) -> bool:
        return bool(
            self.db.execute(
                "UPDATE jobs SET payload=payload-'restore_discover' WHERE id=%s AND payload->>'restore_discover'='true'",
                (job.id,),
            ).rowcount
        )

    def restore_feed_discovery(self, feed: str) -> None:
        now = self.wall_clock()
        self.db.execute(
            "UPDATE jobs SET payload=jsonb_set(payload,'{restore_discover}','true'::jsonb) WHERE kind='discover' AND item=%s AND status='running'",
            (feed,),
        )
        job_write(
            self.db,
            """UPDATE jobs SET status='pending',next=CASE WHEN retry_at>%s THEN next ELSE 0 END,
            retry_at=CASE WHEN retry_at>%s THEN retry_at ELSE NULL END,
            problem_since=NULL,reason_message=NULL,reason_code=NULL
            WHERE kind='discover' AND item=%s AND status IN ('done','cancelled')""",
            (now, now, feed),
        )

    def enqueue_fetch(self, item: str) -> None:
        lock_graph(self.db)
        now = self.wall_clock()
        job_write(
            self.db,
            "INSERT INTO jobs ( kind , item , queued_wall ) VALUES ( 'fetch' , %s , extract(epoch FROM clock_timestamp()) ) ON CONFLICT ( kind , item ) DO UPDATE SET queued_wall = CASE WHEN jobs.status != 'pending' THEN excluded.queued_wall ELSE jobs.queued_wall END , status = 'pending' , manual_once = false , reason_code = NULL , reason_message = NULL , problem_since = NULL , next = CASE WHEN jobs . reason_code LIKE '%%FloodWaitError' OR ( jobs . wait_scope IS NOT NULL AND jobs . retry_at > %s ) THEN jobs . next ELSE 0 END , retry_at = CASE WHEN jobs . reason_code LIKE '%%FloodWaitError' OR ( jobs . wait_scope IS NOT NULL AND jobs . retry_at > %s ) THEN jobs . retry_at ELSE NULL END , generation = jobs . generation + 1",
            (item, now, now),
        )

    def saved_execution(self, job: Job, input_hash: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT execution_settings->'parameters' FROM jobs WHERE id=%s AND execution_settings->>'generation'=%s::text AND input_snapshot->>'input_hash'=%s",
            (job.id, job.generation, input_hash),
        ).fetchone()
        return dict(row[0]) if row and row[0] is not None else None

    def save_execution(self, job: Job, input_hash: str, origin: dict[str, Any]) -> None:
        require_transaction(self.db)
        changed = self.db.execute(
            """UPDATE jobs SET execution_settings=jsonb_build_object(
            'generation',%s::bigint,'parameters',%s::jsonb)
            WHERE id=%s AND generation=%s AND status='running'""",
            (job.generation, json.dumps(origin), job.id, job.generation),
        ).rowcount
        if changed != 1:
            raise JobRejected('Attempt no longer owns this job')

    def forget_execution(self, kind: str, item: str) -> None:
        require_transaction(self.db)
        self.db.execute('UPDATE jobs SET execution_settings=NULL WHERE kind=%s AND item=%s', (kind, item))

    @contextmanager
    def transaction(self, admitted: Callable[[], bool]) -> Iterator[None]:
        with transaction(self.db, admitted=admitted):
            yield

    def defer_captions(self, job: Job, now: float, delay: float, reason: str) -> None:
        lock_graph(self.db)
        job_write(
            self.db,
            "UPDATE jobs SET queued_wall = CASE WHEN kind IN ('discover','fetch','download_media') AND status != 'pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END , status = 'pending' , next = %s , reason_code = NULL , reason_message = %s , problem_since = "
            + problem_since('NULL')
            + " WHERE id = %s AND generation = %s AND status = 'running'",
            (now + max(0.05, delay), reason, job.id, job.generation),
        )

    def begin_collection_effects(self, effects: CollectionEffects, job: Job) -> CollectionApplicationState:
        db = self.db
        require_write(db)
        lock_graph(db)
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
        if self.db.transaction_depth:
            self.db.transaction_failed = True

    def check_collection_effects(self, effects: CollectionEffects, state: CollectionApplicationState) -> None:
        context = self.db.transaction_context
        captures = context.resources.get(_COLLECTION_CAPTURES, {}) if context is not None else {}
        registered = captures.get(id(effects))
        if (
            not self.db.transaction_depth
            or state.effects is not effects
            or not registered
            or registered[3] is not state.capture_state
        ):
            raise RuntimeError('Collection effects require their owning transaction')

    def complete_collection_effects(self, effects: CollectionEffects, state: CollectionApplicationState) -> None:
        self.check_collection_effects(effects, state)
        self.fault('collection_effects_before_completion')
        state.capture_state['applied'] = True
        context = self.db.transaction_context
        if context is not None:
            context.resources.get(_COLLECTION_CAPTURES, {}).pop(id(effects), None)

    def cancel_history(self, feed: str) -> None:
        lock_graph(self.db)
        job_write(
            self.db,
            "UPDATE jobs SET status = 'cancelled' , generation = generation + 1 , reason_code = NULL , reason_message = NULL , problem_since = NULL WHERE kind = 'fetch' AND status <> 'done' AND item IN ( SELECT item FROM history_members WHERE feed = %s )",
            (feed,),
        )

    def replace_media_input(self, job: Job) -> None:
        lock_graph(self.db)
        job_write(
            self.db,
            """UPDATE jobs SET queued_wall=CASE WHEN kind IN ('discover','fetch','download_media') AND status<>'pending'
                THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END,
                status='pending', generation=generation+1,
                next=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN next ELSE 0 END,
                problem_since=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN problem_since ELSE NULL END,
                reason_message=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_message ELSE NULL END,
                reason_code=CASE WHEN wait_scope IS NOT NULL AND retry_at>%s THEN reason_code ELSE NULL END
                WHERE id=%s AND generation=%s AND status='running'""",
            (*([self.wall_clock()] * 4), job.id, job.generation),
        )

    def claim(self, row: Row | None) -> Job | None:
        if not row:
            return None
        if row['kind'] in ('fetch', 'download_media', 'filter', 'theses'):
            lock_graph(self.db)
        # Keep dispatch generations monotonic even when every old job was removed.
        claimed = transitions.claim(self.db, row['id'], row['generation']).fetchone()
        if claimed is None:
            return None
        transitions.dispatch(self.db, str(claimed['generation']))
        return Job(claimed['id'], claimed['kind'], claimed['item'], claimed['generation'])

    def fail(self, job: Job, issue: AdapterIssue, settings: dict[str, Any], *, cancelled: bool) -> None:
        row = expect_row(self.db.execute('SELECT retry_delay FROM jobs WHERE id = %s', (job.id,)).fetchone())

        delay = min(settings['max_seconds'], max(settings['initial_seconds'], row['retry_delay'] * 2))
        status = 'cancelled' if cancelled else failure_status(issue)
        until = (
            max(self.wall_clock() + delay, issue.retry_at.timestamp() if issue.retry_at else 0)
            if status == 'pending'
            else None
        )
        since = 'NULL' if cancelled else problem_since()

        deadline = self.clock() + max(0, until - self.wall_clock()) if until else 0
        job_write(
            self.db,
            f"""UPDATE jobs SET queued_wall=CASE WHEN kind IN ('discover','fetch','download_media')
                AND status<>'pending' AND %s='pending' THEN extract(epoch FROM clock_timestamp()) ELSE queued_wall END,
                status=%s,next=%s,retry_at=%s,retry_delay=%s,wait_scope=%s,reason_message=%s,reason_code=%s,
                problem_since={since}
                WHERE id=%s AND generation=%s AND status='running' AND kind=%s AND item=%s""",
            (
                status,
                status,
                deadline,
                until,
                delay,
                issue.scope if issue.kind == AdapterErrorKind.source_wait else None,
                None if cancelled else issue.message,
                None if cancelled else issue.code,
                *((issue.code,) if not cancelled else ()),
                job.id,
                job.generation,
                job.kind,
                job.item,
            ),
        )


def failure_status(issue: AdapterIssue) -> str:
    return (
        'pending'
        if issue.kind in (AdapterErrorKind.temporary, AdapterErrorKind.source_wait)
        else 'unavailable'
        if issue.kind == AdapterErrorKind.unavailable
        else 'failed'
    )
